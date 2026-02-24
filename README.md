# client_data_processing

# Vendor Data Cleaner API

A FastAPI service that cleans and enriches vendor invoice data from CSV/Excel files.

---

## Pipeline Overview

```
User (Postman / Frontend)
        │
        │  POST /process-vendor-data
        │  payload: user_id, file (.csv / .xlsx)
        ▼
┌─────────────────────────────┐
│        FastAPI Endpoint     │
│  - Validate file type       │
│  - Load OpenAI key from .env│
│  - Read file → DataFrame    │
└────────────┬────────────────┘
             │
             ▼
┌───────────────────────────────────────────────────────────┐
│                  VendorDateCleaner.run()                  │
│                                                           │
│  1. fix_invoice_dates()                                   │
│     └─ normalize_date()                                   │
│        Parses any date format → YYYY-MM-DD                │
│                                                           │
│  2. create_currency_and_total_spend()                     │
│     └─ extract_currency_and_amount()                      │
│        ├─ price_parser  →  detect symbol + amount         │
│        ├─ babel         →  symbol → ISO currency code     │
│        ├─ [fallback] ai_currency_parser()  (GPT-4o-mini)  │
│        └─ [fallback] country → currency simple map        │
│                                                           │
│  3. create_usd_amount()                                   │
│     └─ convert_to_usd()                                   │
│        └─ yfinance  →  live forex rate → Amount_USD       │
│                                                           │
│  4. create_location_columns()                             │
│     └─ parse_vendor_location()                            │
│        ├─ libpostal  →  parse raw address string          │
│        ├─ normalize_country_name() via pycountry          │
│        └─ outputs: city, state, country                   │
│                                                           │
│  5. create_industry_column()                              │
│     └─ ai_classify_industry()  (GPT-4o-mini)              │
│        ├─ Input: Vendor_Name + Notes                      │
│        └─ Output: Industry, Urgency_Level                 │
└───────────────────────────────────────────────────────────┘
             │
             ▼
┌───────────────────────────────┐
│     Output CSV returned       │
│  vendor_cleaned_{user_id}.csv │
└───────────────────────────────┘
```

---

## Output Column Order

| Column | Description |
| Vendor_Name | Original vendor name |
| Invoice_Date | Normalized to YYYY-MM-DD |
| Vendor_Location_Raw | Original raw location string |
| Notes | Original notes |
| Currency | ISO 3-letter currency code |
| Total_Spend | Cleaned numeric amount |
| Amount_USD | Converted to USD via live forex |
| city | Parsed from raw location |
| state | Parsed from raw location |
| country | Normalized country name |
| Industry | AI-classified industry |
| Urgency_Level | Low / Medium / High from notes |

---

## Setup

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Create .env file
echo "OPENAI_API_KEY=sk-proj-..." > .env

# 3. Run the server
uvicorn main:app --reload
```

---

## API Usage

**Endpoint:** `POST /process-vendor-data`

| Field | Type | Description |
|---|---|---|
| user_id | Form | Unique identifier for the request |
| file | File | CSV or Excel file to process |

**Example (curl):**
```bash
curl -X POST http://localhost:8000/process-vendor-data \
  -F "user_id=user123" \
  -F "file=@vendor_data.csv"
```

Response: cleaned CSV file download.

---

## External Services Used

| Service | Purpose |
|---|---|
| OpenAI GPT-4o-mini | Currency parsing fallback + Industry classification |
| yFinance | Live forex rates for USD conversion |
| libpostal | Address parsing |
| pycountry | Country name normalization |