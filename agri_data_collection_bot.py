"""
============================================================
  AgriBot — Module 1: Data Collection Bot
  Technology : Selenium + Python
  Purpose    : Scrapes fertilizer prices & stock levels
               from supplier websites every morning
  Schedule   : 6:00 AM daily (via Windows Task Scheduler
               or Linux cron job)
============================================================
"""

import time
import csv
import json
import logging
import sqlite3
import smtplib
from datetime import datetime
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    TimeoutException,
    NoSuchElementException,
    WebDriverException,
)
from webdriver_manager.chrome import ChromeDriverManager


# ─────────────────────────────────────────────
#  CONFIGURATION  (edit these values)
# ─────────────────────────────────────────────
CONFIG = {
    # Output paths
    "csv_output"  : "fertilizer_data.csv",
    "json_output" : "fertilizer_data.json",
    "db_path"     : "agribot.db",
    "log_file"    : "agribot_collection.log",

    # Selenium settings
    "headless"    : True,          # True = run silently in background
    "page_timeout": 30,            # seconds to wait for page load
    "element_wait": 10,            # seconds to wait for elements

    # Email alert settings (fill in your details)
    "send_email"  : False,         # Set True to enable email alerts
    "smtp_server" : "smtp.gmail.com",
    "smtp_port"   : 587,
    "email_from"  : "your_email@gmail.com",
    "email_pass"  : "your_app_password",
    "email_to"    : "manager@agri.tn.gov.in",

    # Low stock threshold (bags)
    "low_stock_threshold": 100,
}

# ─────────────────────────────────────────────
#  TARGET SUPPLIER WEBSITES
#  Add / remove suppliers here freely
# ─────────────────────────────────────────────
SUPPLIERS = [
    {
        "name"          : "Sri Murugan Agro Traders",
        "url"           : "https://example-supplier1.com/fertilizers",
        "login_required": False,
        # CSS selectors — update to match real website
        "selectors": {
            "product_rows"  : "table.product-list tr.item",
            "product_name"  : "td.product-name",
            "price"         : "td.price",
            "stock"         : "td.stock-qty",
            "unit"          : "td.unit",
        },
    },
    {
        "name"          : "Annamalai Fertilizers",
        "url"           : "https://example-supplier2.com/products",
        "login_required": True,
        "login_url"     : "https://example-supplier2.com/login",
        "username"      : "your_username",
        "password"      : "your_password",
        "login_selectors": {
            "username_field": "#username",
            "password_field": "#password",
            "login_button"  : "#login-btn",
        },
        "selectors": {
            "product_rows"  : "div.product-card",
            "product_name"  : "h3.name",
            "price"         : "span.price-value",
            "stock"         : "span.available-qty",
            "unit"          : "span.unit-label",
        },
    },
    # ── Add more suppliers here ──
]

# Known fertilizer list for validation
KNOWN_FERTILIZERS = [
    "Urea", "DAP", "MOP", "NPK", "SSP",
    "Ammonium Sulphate", "Zinc Sulphate",
    "Potassium Chloride", "Super Phosphate",
]


# ─────────────────────────────────────────────
#  LOGGING SETUP
# ─────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.FileHandler(CONFIG["log_file"]),
        logging.StreamHandler(),            # also print to console
    ],
)
log = logging.getLogger("AgriBot.DataCollection")


# ─────────────────────────────────────────────
#  DATABASE SETUP
# ─────────────────────────────────────────────
def setup_database():
    """Create SQLite tables if they don't exist."""
    conn = sqlite3.connect(CONFIG["db_path"])
    cur  = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS fertilizer_prices (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            scraped_at    TEXT    NOT NULL,
            supplier      TEXT    NOT NULL,
            product_name  TEXT    NOT NULL,
            price_inr     REAL,
            stock_qty     INTEGER,
            unit          TEXT,
            low_stock     INTEGER DEFAULT 0
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS scrape_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            run_at      TEXT NOT NULL,
            supplier    TEXT NOT NULL,
            status      TEXT NOT NULL,
            records     INTEGER DEFAULT 0,
            error_msg   TEXT
        )
    """)

    conn.commit()
    conn.close()
    log.info("Database ready: %s", CONFIG["db_path"])


def save_to_database(records):
    """Insert scraped records into SQLite."""
    conn = sqlite3.connect(CONFIG["db_path"])
    cur  = conn.cursor()

    for r in records:
        low = 1 if (r["stock_qty"] or 0) < CONFIG["low_stock_threshold"] else 0
        cur.execute("""
            INSERT INTO fertilizer_prices
                (scraped_at, supplier, product_name, price_inr, stock_qty, unit, low_stock)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            r["scraped_at"], r["supplier"], r["product_name"],
            r["price_inr"],  r["stock_qty"], r["unit"], low,
        ))

    conn.commit()
    conn.close()
    log.info("Saved %d records to database.", len(records))


def log_run(supplier, status, records=0, error_msg=None):
    """Log each scrape run result to DB."""
    conn = sqlite3.connect(CONFIG["db_path"])
    cur  = conn.cursor()
    cur.execute(
        "INSERT INTO scrape_log (run_at, supplier, status, records, error_msg) VALUES (?,?,?,?,?)",
        (datetime.now().isoformat(), supplier, status, records, error_msg),
    )
    conn.commit()
    conn.close()


# ─────────────────────────────────────────────
#  SELENIUM DRIVER
# ─────────────────────────────────────────────
def build_driver():
    """Build and return a configured Chrome WebDriver."""
    options = Options()

    if CONFIG["headless"]:
        options.add_argument("--headless=new")     # new headless mode (Chrome 112+)

    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--log-level=3")          # suppress Chrome console noise
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)

    # Mimic a real browser user-agent
    options.add_argument(
        "user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )

    service = Service(ChromeDriverManager().install())
    driver  = webdriver.Chrome(service=service, options=options)
    driver.set_page_load_timeout(CONFIG["page_timeout"])

    log.info("Chrome WebDriver started (headless=%s)", CONFIG["headless"])
    return driver


# ─────────────────────────────────────────────
#  LOGIN HELPER
# ─────────────────────────────────────────────
def login(driver, supplier):
    """Log in to a supplier website if credentials are required."""
    sel = supplier["login_selectors"]
    log.info("[%s] Logging in at %s", supplier["name"], supplier["login_url"])

    driver.get(supplier["login_url"])
    wait = WebDriverWait(driver, CONFIG["element_wait"])

    wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, sel["username_field"])))

    driver.find_element(By.CSS_SELECTOR, sel["username_field"]).send_keys(supplier["username"])
    driver.find_element(By.CSS_SELECTOR, sel["password_field"]).send_keys(supplier["password"])
    driver.find_element(By.CSS_SELECTOR, sel["login_button"]).click()

    time.sleep(2)   # wait for redirect after login
    log.info("[%s] Login successful.", supplier["name"])


# ─────────────────────────────────────────────
#  DATA CLEANING HELPERS
# ─────────────────────────────────────────────
def clean_price(raw: str) -> float:
    """Convert '₹1,350.00/bag' → 1350.0"""
    if not raw:
        return 0.0
    cleaned = (
        raw.replace("₹", "").replace(",", "")
           .replace("/bag", "").replace("/kg", "")
           .replace("Rs.", "").replace("INR", "")
           .strip()
    )
    try:
        return float(cleaned.split()[0])
    except (ValueError, IndexError):
        return 0.0


def clean_stock(raw: str) -> int:
    """Convert '850 bags' → 850"""
    if not raw:
        return 0
    digits = "".join(c for c in raw if c.isdigit())
    return int(digits) if digits else 0


def clean_name(raw: str) -> str:
    return raw.strip().title()


# ─────────────────────────────────────────────
#  CORE SCRAPER
# ─────────────────────────────────────────────
def scrape_supplier(driver, supplier) -> list:
    """
    Navigate to supplier page and scrape fertilizer data.
    Returns list of dicts with keys:
        scraped_at, supplier, product_name, price_inr, stock_qty, unit
    """
    records = []
    sel     = supplier["selectors"]
    now     = datetime.now().isoformat(timespec="seconds")

    log.info("[%s] Opening: %s", supplier["name"], supplier["url"])

    try:
        # ── Login if required ──────────────────────────
        if supplier.get("login_required"):
            login(driver, supplier)

        # ── Load product page ──────────────────────────
        driver.get(supplier["url"])
        wait = WebDriverWait(driver, CONFIG["element_wait"])

        # Wait until product rows appear
        wait.until(EC.presence_of_all_elements_located(
            (By.CSS_SELECTOR, sel["product_rows"])
        ))

        rows = driver.find_elements(By.CSS_SELECTOR, sel["product_rows"])
        log.info("[%s] Found %d product rows.", supplier["name"], len(rows))

        for row in rows:
            try:
                name  = clean_name(row.find_element(By.CSS_SELECTOR, sel["product_name"]).text)
                price = clean_price(row.find_element(By.CSS_SELECTOR, sel["price"]).text)
                stock = clean_stock(row.find_element(By.CSS_SELECTOR, sel["stock"]).text)
                unit  = row.find_element(By.CSS_SELECTOR, sel["unit"]).text.strip()

                # Skip blank rows
                if not name:
                    continue

                records.append({
                    "scraped_at"  : now,
                    "supplier"    : supplier["name"],
                    "product_name": name,
                    "price_inr"   : price,
                    "stock_qty"   : stock,
                    "unit"        : unit,
                })

                log.info(
                    "  %-30s  ₹%-8.2f  Stock: %4d %s",
                    name, price, stock, unit,
                )

            except NoSuchElementException as e:
                log.warning("[%s] Skipping row — element not found: %s", supplier["name"], e)

        log.info("[%s] Scraped %d records.", supplier["name"], len(records))

    except TimeoutException:
        log.error("[%s] Page timed out.", supplier["name"])
        log_run(supplier["name"], "TIMEOUT", error_msg="Page load timeout")

    except WebDriverException as e:
        log.error("[%s] WebDriver error: %s", supplier["name"], e)
        log_run(supplier["name"], "ERROR", error_msg=str(e))

    return records


# ─────────────────────────────────────────────
#  EXPORT HELPERS
# ─────────────────────────────────────────────
def save_csv(records):
    """Append today's records to the CSV file."""
    if not records:
        return
    fieldnames = ["scraped_at", "supplier", "product_name", "price_inr", "stock_qty", "unit"]
    with open(CONFIG["csv_output"], "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if f.tell() == 0:
            writer.writeheader()
        writer.writerows(records)
    log.info("CSV saved → %s", CONFIG["csv_output"])


def save_json(records):
    """Save today's records to JSON (overwrites each run)."""
    with open(CONFIG["json_output"], "w", encoding="utf-8") as f:
        json.dump(records, f, indent=2, ensure_ascii=False)
    log.info("JSON saved → %s", CONFIG["json_output"])


# ─────────────────────────────────────────────
#  EMAIL ALERT
# ─────────────────────────────────────────────
def send_alert_email(low_stock_items):
    """Send email alert if any items have low stock."""
    if not CONFIG["send_email"] or not low_stock_items:
        return

    subject = f"[AgriBot Alert] Low Stock Detected — {datetime.now().strftime('%d %b %Y')}"
    body_lines = ["The following fertilizers are running low:\n"]

    for item in low_stock_items:
        body_lines.append(
            f"  • {item['product_name']} ({item['supplier']})"
            f"  —  Stock: {item['stock_qty']} bags  |  Price: ₹{item['price_inr']}"
        )

    body_lines.append("\n\nPlease raise reorder requests immediately.")
    body = "\n".join(body_lines)

    msg = MIMEMultipart()
    msg["From"]    = CONFIG["email_from"]
    msg["To"]      = CONFIG["email_to"]
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))

    try:
        with smtplib.SMTP(CONFIG["smtp_server"], CONFIG["smtp_port"]) as server:
            server.starttls()
            server.login(CONFIG["email_from"], CONFIG["email_pass"])
            server.sendmail(CONFIG["email_from"], CONFIG["email_to"], msg.as_string())
        log.info("Low-stock alert email sent to %s", CONFIG["email_to"])
    except Exception as e:
        log.error("Failed to send email: %s", e)


# ─────────────────────────────────────────────
#  SUMMARY PRINTER
# ─────────────────────────────────────────────
def print_summary(all_records):
    """Print a clean summary table to the console."""
    print("\n" + "=" * 65)
    print("  AGRIBOT DATA COLLECTION — SUMMARY")
    print("=" * 65)
    print(f"  {'Product':<28} {'Supplier':<22} {'Price':>8}  {'Stock':>6}")
    print("-" * 65)
    for r in all_records:
        flag = " ⚠ LOW" if r["stock_qty"] < CONFIG["low_stock_threshold"] else ""
        print(
            f"  {r['product_name']:<28} {r['supplier']:<22}"
            f"  ₹{r['price_inr']:>6.0f}  {r['stock_qty']:>5}{flag}"
        )
    print("=" * 65)
    print(f"  Total records collected: {len(all_records)}")
    print(f"  Run completed at: {datetime.now().strftime('%d %b %Y %H:%M:%S')}")
    print("=" * 65 + "\n")


# ─────────────────────────────────────────────
#  MAIN BOT RUNNER
# ─────────────────────────────────────────────
def run_data_collection_bot():
    """
    Main entry point.
    Initialises DB, launches Chrome, scrapes all suppliers,
    saves outputs, sends alerts, and quits cleanly.
    """
    log.info("=" * 55)
    log.info("  AgriBot — Data Collection Module STARTED")
    log.info("=" * 55)

    setup_database()

    all_records  = []
    driver       = build_driver()

    try:
        for supplier in SUPPLIERS:
            log.info("─── Processing supplier: %s ───", supplier["name"])
            records = scrape_supplier(driver, supplier)

            if records:
                all_records.extend(records)
                save_to_database(records)
                log_run(supplier["name"], "SUCCESS", records=len(records))
            else:
                log.warning("[%s] No data collected.", supplier["name"])
                log_run(supplier["name"], "NO_DATA")

            time.sleep(2)   # polite delay between suppliers

    finally:
        driver.quit()
        log.info("Chrome WebDriver closed.")

    # ── Save outputs ──────────────────────────────
    if all_records:
        save_csv(all_records)
        save_json(all_records)
        print_summary(all_records)

        # Check low stock and alert
        low_stock = [
            r for r in all_records
            if r["stock_qty"] < CONFIG["low_stock_threshold"]
        ]
        if low_stock:
            log.warning("%d fertilizer(s) below stock threshold!", len(low_stock))
            send_alert_email(low_stock)
    else:
        log.error("No records collected from any supplier.")

    log.info("AgriBot Data Collection — COMPLETE")
    return all_records


# ─────────────────────────────────────────────
#  SCHEDULER (runs daily at 6 AM)
# ─────────────────────────────────────────────
def start_scheduler():
    """
    Run the bot automatically every day at 6:00 AM.
    Uses the 'schedule' library.
    Install: pip install schedule
    """
    try:
        import schedule
    except ImportError:
        print("Install scheduler: pip install schedule")
        return

    log.info("Scheduler started — bot will run daily at 06:00 AM")
    schedule.every().day.at("06:00").do(run_data_collection_bot)

    while True:
        schedule.run_pending()
        time.sleep(60)   # check every minute


# ─────────────────────────────────────────────
#  ENTRY POINT
# ─────────────────────────────────────────────
if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "--schedule":
        # Run on schedule: python agri_data_collection_bot.py --schedule
        start_scheduler()
    else:
        # Run once immediately: python agri_data_collection_bot.py
        run_data_collection_bot()
