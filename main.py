import os
import re
import json
import logging
import tempfile
import pandas as pd

from fastapi import FastAPI, File, Form, UploadFile, HTTPException
from fastapi.responses import FileResponse
from dotenv import load_dotenv
from dateutil import parser

from price_parser import Price
from babel.numbers import get_currency_symbol, list_currencies
import yfinance as yf
from postal.parser import parse_address
import pycountry

import openai

load_dotenv()
openai.api_key = os.getenv("OPENAI_API_KEY")
if not openai.api_key:
    raise RuntimeError("OPENAI_API_KEY not set in .env file")


# ─────────────────────────────────────────
# Logging
# ─────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("vendor_cleaner")

# ─────────────────────────────────────────
# FastAPI app
# ─────────────────────────────────────────
app = FastAPI(title="Vendor Data Cleaner API")


# ─────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────
def normalize_country_name(country_value):
    if not country_value or country_value == "Unknown":
        return "Unknown"
    value = country_value.strip()
    try:
        return pycountry.countries.lookup(value).name
    except LookupError:
        return value.title()


# ─────────────────────────────────────────
# Core cleaner class
# ─────────────────────────────────────────
class VendorDateCleaner:
    def __init__(self, df: pd.DataFrame):
        self.df = df

    # ── Date ──────────────────────────────
    def normalize_date(self, date_str):
        try:
            dt = parser.parse(str(date_str), dayfirst=True, fuzzy=True)
            return dt.strftime("%Y-%m-%d")
        except Exception as e:
            logger.warning("Date normalization failed for '%s': %s", date_str, e)
            return None

    def fix_invoice_dates(self):
        logger.info("Normalizing Invoice_Date column")
        self.df["Invoice_Date"] = self.df["Invoice_Date"].apply(self.normalize_date)

    # ── AI currency fallback ───────────────
    def ai_currency_parser(self, raw_value, location=None):
        prompt = f"""
            Extract currency code (ISO 3-letter) and numeric amount.
            If currency is not found in the value, infer it from the vendor location.
            Input: {raw_value}
            Vendor Location: {location if location else "Unknown"}
            Return JSON only:
            {{
            "currency": "...",
            "amount": number
            }}
            """
        try:
            response = openai.ChatCompletion.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": prompt}],
                temperature=0,
            )
            content = response["choices"][0]["message"]["content"]
            content = re.sub(r"```(?:json)?", "", content).strip()
            result = json.loads(content)
            logger.info("AI currency parser result: %s", result)
            return result.get("currency"), float(result.get("amount"))
        except Exception as e:
            logger.error("AI currency parser error: %s", e)
            return None, None

    # ── Currency + amount ──────────────────
    def extract_currency_and_amount(self, value, location):
        if pd.isna(value):
            return None, 0.0

        text = str(value).strip()
        price = Price.fromstring(text)
        amount = float(price.amount) if price.amount else None
        detected = price.currency
        currency_code = None

        if detected:
            detected = detected.strip().upper()
            if len(detected) == 3 and detected.isalpha():
                currency_code = detected
            else:
                for code in list_currencies():
                    try:
                        if get_currency_symbol(code) == detected:
                            currency_code = code
                            break
                    except Exception:
                        pass

        if amount is None:
            try:
                amount = float(re.sub(r"[^\d\.\-]", "", text))
            except Exception:
                amount = None

        if currency_code is None or amount is None:
            logger.debug("Falling back to AI for currency parsing: '%s'", value)
            ai_curr, ai_amt = self.ai_currency_parser(value, location)
            if currency_code is None:
                currency_code = ai_curr
            if amount is None:
                amount = ai_amt

        if currency_code is None and location:
            city, state, country = self.parse_vendor_location(location)
            if country:
                country = country.strip().upper()
                simple_map = {
                    "UAE": "AED",
                    "UNITED ARAB EMIRATES": "AED",
                    "US": "USD",
                    "USA": "USD",
                    "UNITED STATES": "USD",
                    "CANADA": "CAD",
                    "GB": "GBP",
                    "UK": "GBP",
                    "UNITED KINGDOM": "GBP",
                    "INDIA": "INR"
                }
                currency_code = simple_map.get(country, currency_code)

        if amount is None:
            amount = 0.0

        return currency_code, amount

    def create_currency_and_total_spend(self):
        logger.info("Extracting currency and total spend")
        extracted = self.df.apply(
            lambda row: pd.Series(
                self.extract_currency_and_amount(
                    row["Total_Spend"], row["Vendor_Location_Raw"]
                ),
                index=["Currency", "Total_Spend"],
            ),
            axis=1,
        )
        # Drop original Total_Spend; re-add Currency then Total_Spend to preserve order
        self.df.drop(columns=["Total_Spend"], inplace=True)
        self.df["Currency"] = extracted["Currency"]
        self.df["Total_Spend"] = extracted["Total_Spend"]

    # ── USD conversion ─────────────────────
    def convert_to_usd(self, currency, amount):
        if amount is None:
            return 0.0
        if currency is None:
            return round(amount, 2)
        if currency == "USD":
            return round(amount, 2)
        try:
            ticker = yf.Ticker(f"{currency}USD=X")
            rate = ticker.info["regularMarketPrice"]
            logger.debug("Exchange rate %s->USD: %s", currency, rate)
            return round(amount * rate, 2)
        except Exception as e:
            logger.error("USD conversion error for %s: %s", currency, e)
            return round(amount, 2)

    def create_usd_amount(self):
        logger.info("Converting amounts to USD")
        self.df["Amount_USD"] = self.df.apply(
            lambda row: self.convert_to_usd(row["Currency"], row["Total_Spend"]),
            axis=1,
        )

    # ── Location parsing ───────────────────
    def parse_vendor_location(self, raw_location):
        if not raw_location:
            return "Unknown", "Unknown", "Unknown"

        text = str(raw_location).strip()
        parsed = parse_address(text)

        city_parts, state_parts, country_parts = [], [], []

        for value, label in parsed:
            if label in ["city", "suburb", "state_district"]:
                city_parts.append(value)
            elif label in ["state", "region"]:
                state_parts.append(value)
            elif label in ["country", "country_region"]:
                country_parts.append(value)
            elif label == "house":
                words = value.split()
                if len(words) == 2:
                    city_parts.append(words[0])
                    country_parts.append(words[1])

        city = " ".join(city_parts).title() if city_parts else "Unknown"
        state = " ".join(state_parts).title() if state_parts else "Unknown"
        raw_country = " ".join(country_parts) if country_parts else "Unknown"
        country = normalize_country_name(raw_country)

        return city, state, country

    def create_location_columns(self):
        logger.info("Parsing vendor locations")
        locations = self.df["Vendor_Location_Raw"].apply(self.parse_vendor_location)
        self.df[["city", "state", "country"]] = pd.DataFrame(
            locations.tolist(), index=self.df.index
        )

    # ── AI industry classification ─────────
    def ai_classify_industry(self, vendor_name, notes):
        prompt = f"""
            Classify the vendor into ONE industry category and extract urgency level from the notes.

            Vendor Name: {vendor_name}
            Notes: {notes}

            Choose the most appropriate industry from:
            SaaS, Logistics, Utilities, Healthcare, Finance, Manufacturing,
            Legal, Consulting, Construction, Retail, Hospitality, IT Services,
            Real Estate, Energy, Transportation, Marketing, Other

            Urgency Level: Low, Medium, High (based on sentiment/keywords in Notes)

            Return JSON only:
            {{
                "industry": "...",
                "urgency": "..."
            }}
            """
        try:
            response = openai.ChatCompletion.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": prompt}],
                temperature=0,
            )
            content = response["choices"][0]["message"]["content"]
            content = re.sub(r"```(?:json)?", "", content).strip()
            result = json.loads(content)
            logger.info("Industry classification result: %s", result)
            return result.get("industry", "Other"), result.get("urgency", "Low")
        except Exception as e:
            logger.error("Industry classification error: %s", e)
            return "Other", "Low"

    def create_industry_column(self):
        logger.info("Classifying vendors by industry")
        self.df[["Industry", "Urgency_Level"]] = self.df.apply(
            lambda row: pd.Series(
                self.ai_classify_industry(row["Vendor_Name"], row["Notes"])
            ),
            axis=1,
        )

    # ── Pipeline ───────────────────────────
    def run(self) -> pd.DataFrame:
        logger.info("Starting vendor data cleaning pipeline")
        self.fix_invoice_dates()
        self.create_currency_and_total_spend()
        self.create_usd_amount()
        self.create_location_columns()
        self.create_industry_column()
        logger.info("Pipeline completed successfully")
        return self.df


# ─────────────────────────────────────────
# API endpoint
# ─────────────────────────────────────────
@app.post("/process-vendor-data")
async def process_vendor_data(
    user_id: str = Form(...),
    file: UploadFile = File(...),
):
    logger.info("Received request from user_id=%s, file=%s", user_id, file.filename)

    # Validate file type
    filename = file.filename or ""
    if not (filename.endswith(".csv") or filename.endswith(".xlsx") or filename.endswith(".xls")):
        logger.warning("Unsupported file type: %s", filename)
        raise HTTPException(status_code=400, detail="Only CSV or Excel files are supported.")

    # Read file into DataFrame
    try:
        contents = await file.read()
        with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(filename)[1]) as tmp:
            tmp.write(contents)
            tmp_path = tmp.name

        if filename.endswith(".csv"):
            df = pd.read_csv(tmp_path)
        else:
            df = pd.read_excel(tmp_path)

        logger.info("File loaded successfully: %d rows, %d columns", len(df), len(df.columns))
    except Exception as e:
        logger.error("Failed to read uploaded file: %s", e)
        raise HTTPException(status_code=422, detail=f"Failed to read file: {e}")
    finally:
        os.unlink(tmp_path)

    # Run pipeline
    try:
        cleaner = VendorDateCleaner(df)
        cleaned_df = cleaner.run()
    except Exception as e:
        logger.error("Pipeline error for user_id=%s: %s", user_id, e)
        raise HTTPException(status_code=500, detail=f"Processing error: {e}")

    # Save output CSV
    output_filename = f"vendor_cleaned_{user_id}.csv"
    output_path = os.path.join(tempfile.gettempdir(), output_filename)
    cleaned_df.to_csv(output_path, index=False)
    logger.info("Output saved to %s", output_path)

    return FileResponse(
        path=output_path,
        media_type="text/csv",
        filename=output_filename,
    )