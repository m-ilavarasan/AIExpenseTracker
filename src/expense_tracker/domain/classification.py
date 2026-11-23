import hashlib
import re
import unicodedata

from .models import (
    CategorizationSource,
    Direction,
    ReviewStatus,
    TransactionType,
)

CATEGORIES = (
    "Food & Dining",
    "Groceries",
    "Utilities & Bills",
    "Investments & SIP",
    "Travel & Fuel",
    "Shopping",
    "Rent & Housing",
    "Medical & Health",
    "Personal Transfer",
    "Other",
    "Other Invest",
    "Fees",
    "Education",
    "Personal Care",
    "Entertainment & Recreation",
    "Insurance",
    "Donations & Gifts",
    "Own Account Transfer",
    "Credit Card Bill Payment",
    "Loan / EMI Repayment",
    "Cash Withdrawal",
    "Deposit",
    "Interest / Dividend Received",
    "Refund / Reversal",
    "Salary / Income",
    "Other Income",
    "Unknown / Review Required",
)
_MOVEMENT_CATEGORIES = {
    "Personal Transfer",
    "Investments & SIP",
    "Other Invest",
    "Own Account Transfer",
    "Credit Card Bill Payment",
    "Loan / EMI Repayment",
    "Cash Withdrawal",
    "Deposit",
}
_INCOME_CATEGORIES = {
    "Salary / Income", "Other Income", "Interest / Dividend Received"
}
_EXCLUDED_EXPENSE_CATEGORIES = (
    _MOVEMENT_CATEGORIES
    | _INCOME_CATEGORIES
    | {"Fees", "Refund / Reversal"}
)

_CATEGORY_RENAMES = {
    "Groceries & Household Supplies": "Groceries",
    "Utilities": "Utilities & Bills",
    "Investment / SIP": "Investments & SIP",
    "Fuel": "Travel & Fuel",
    "Transport & Travel": "Travel & Fuel",
    "Housing & Home": "Rent & Housing",
    "Medical & Healthcare": "Medical & Health",
    "Family & Personal Transfers": "Personal Transfer",
    "Miscellaneous Expense": "Other",
    "Bank Charges & Fees": "Fees",
}


def validate_classification(
    category: str, transaction_type: TransactionType, direction: Direction
) -> None:
  if category not in CATEGORIES:
    raise ValueError("Choose a supported category.")
  if transaction_type == TransactionType.UNKNOWN:
    return
  if category == "Unknown / Review Required":
    raise ValueError("Choose a category before confirming the transaction.")
  if transaction_type == TransactionType.EXPENSE:
    if direction != Direction.DEBIT or category in _EXCLUDED_EXPENSE_CATEGORIES:
      raise ValueError("This category and direction cannot be classified as spending.")
  elif transaction_type == TransactionType.INCOME:
    if direction != Direction.CREDIT or category in _MOVEMENT_CATEGORIES:
      raise ValueError("Income must be a credit and cannot be a financial movement.")
  elif transaction_type == TransactionType.REFUND:
    if direction != Direction.CREDIT or category != "Refund / Reversal":
      raise ValueError("A refund must be a credit in the refund category.")
  elif transaction_type == TransactionType.FEE:
    if direction != Direction.DEBIT or category != "Fees":
      raise ValueError("A fee must be a debit in the Fees category.")
  elif transaction_type == TransactionType.TRANSFER:
    if category not in _MOVEMENT_CATEGORIES:
      raise ValueError("A transfer must use a financial-movement category.")
  elif transaction_type == TransactionType.ADJUSTMENT:
    raise ValueError("An unknown or adjustment transaction must remain marked for review.")

_CATEGORY_RULES = (
    ("Food & Dining", ("SWIGGY", "ZOMATO", "STARBUCKS", "MCDONALD", "DOMINOS", "KFC", "CAFE", "RESTAURANT", "BAKERY", "BIRYANI", "PALM")),
    ("Groceries", ("BLINKIT", "ZEPTO", "INSTAMART", "BIGBASKET", "DMART", "SUPERMARKET", "GROCERY", "VEGETABLE", "MILK", "JEYACHANDRAN RETAIL", "VINAYAGA")),
    ("Travel & Fuel", ("UBER", "OLA", "RAPIDO", "IRCTC", "REDBUS", "INDIGO", "PETROL", "DIESEL", "HPCL", "BPCL", "IOCL", "SHELL", "FASTAG", "VETRIVEL", "VIGNESH", "INDIAN RAILWAY", "TOLL", "METRO")),
    ("Utilities & Bills", ("AIRTEL", "JIO", "ACT FIBERNET", "TNEB", "BESCOM", "ELECTRICITY", "BBPS", "WATER", "GAS", "INDANE", "BROADBAND", "INDIAN OIL")),
    ("Shopping", ("AMAZON", "FLIPKART", "MYNTRA", "AJIO", "DECATHLON", "MEESHO", "NYKAA")),
    ("Rent & Housing", ("RENT", "MAINTENANCE", "HOME REPAIR", "PRABHAKAR")),
    ("Medical & Health", ("PHARMACY", "MEDICAL", "HOSPITAL", "CLINIC", "APOLLO", "MEDPLUS", "1MG", "PHARMEASY", "SRM", "PADMA", "VIJAYA")),
    ("Insurance", ("INSURANCE", "PREMIUM")),
    ("Education", ("SCHOOL", "COLLEGE", "UNIVERSITY", "TUITION", "COURSE")),
    ("Personal Care", ("SALON", "SPA", "BARBER", "COSMETIC")),
    ("Entertainment & Recreation", ("NETFLIX", "SPOTIFY", "PVR", "INOX", "HOTSTAR", "BOOKMYSHOW")),
    ("Donations & Gifts", ("DONATION", "CHARITY", "GIFT")),
)

_INVESTMENT_RULES = (
    ("Investments & SIP", ("INDIAN CLEARING CORP", "ZERODHA", "GROWW", "KUVERA", "CAMS", "KFINTECH", "ANGELONE", "UPSTOX", "HSBC", "LIC", "TATA AIG", "SIP", "MUTUAL FUND")),
    ("Other Invest", ("DHANYA", "SAATVIK", "NAVAJEE")),
)

_FEE_MARKERS = ("BANK CHARGE", "SERVICE CHARGE", "SMS CHARGE", "ATM FEE", "AKG")
_REFUND_MARKERS = ("REFUND", "REVERSAL", "REVERS", "CHARGEBACK")
_TRANSFER_MARKERS = ("UPI", "IMPS", "NEFT", "RTGS", "NACH", "ECS", "TRANSFER")
_TRANSFER_RULES = (
    (("CREDIT CARD", "CARD PAYMENT", "CC PAYMENT"), "Credit Card Bill Payment"),
    (("ATM WDL", "CASH WDL", "CASH WITHDRAWAL", "ATM WITHDRAWAL"), "Cash Withdrawal"),
    (("OWN ACCOUNT", "SELF TRANSFER"), "Own Account Transfer"),
    (("LOAN EMI", "EMI PAYMENT", "LOAN REPAYMENT"), "Loan / EMI Repayment"),
    (("CASH DEPOSIT",), "Deposit"),
)


def _matches_keyword(text: str, marker: str) -> bool:
  if marker == "LIC":
    return re.search(r"\bLIC\b", text) is not None
  return marker in text


def normalize_description(value: str) -> str:
  text = unicodedata.normalize("NFKC", str(value)).upper()
  text = re.sub(r"[\W_]+", " ", text, flags=re.UNICODE)
  return re.sub(r"\s+", " ", text).strip()


def redact_identifiers(value: str) -> str:
  redacted = unicodedata.normalize("NFKC", str(value))
  redacted = re.sub(
      r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b",
      "[REDACTED ID]",
      redacted,
      flags=re.IGNORECASE,
  )
  redacted = re.sub(r"\b[\w.+-]+@[\w.]+\b", "[REDACTED ID]", redacted)
  dates: list[str] = []

  def preserve_date(match: re.Match[str]) -> str:
    dates.append(match.group())
    return f" DATEPLACEHOLDER{len(dates) - 1} "

  redacted = re.sub(
      r"\b(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{2,4})\b",
      preserve_date,
      redacted,
  )

  def redact_phone(match: re.Match[str]) -> str:
    return (
        "[REDACTED NUMBER]"
        if sum(character.isdigit() for character in match.group()) >= 9
        else match.group()
    )

  redacted = re.sub(
      r"(?<!\w)\+?\d[\d\s().-]{7,}\d(?!\w)", redact_phone, redacted
  )
  redacted = re.sub(r"\b\d{6,}\b", "[REDACTED NUMBER]", redacted)
  for index, value in enumerate(dates):
    redacted = redacted.replace(f"DATEPLACEHOLDER{index}", value)
  return redacted


def merchant_label(value: str) -> str:
  text = normalize_description(redact_identifiers(value))
  return text[:80] or "UNKNOWN"


def duplicate_fingerprint(
    account_label: str, transaction_date: str, amount_minor: int, currency: str,
    description: str, direction: str
) -> str:
  fields = (
      account_label.strip().casefold(),
      transaction_date,
      str(amount_minor),
      currency.upper(),
      direction,
      normalize_description(description),
  )
  return hashlib.sha256("\x1f".join(fields).encode("utf-8")).hexdigest()


def classify_transaction(
    description: str, direction: Direction
) -> tuple[TransactionType, str, CategorizationSource, float | None, ReviewStatus]:
  text = normalize_description(description)
  for category, markers in _INVESTMENT_RULES:
    if any(_matches_keyword(text, marker) for marker in markers):
      if direction == Direction.UNKNOWN:
        return TransactionType.UNKNOWN, category, CategorizationSource.RULE, None, ReviewStatus.NEEDS_REVIEW
      return TransactionType.TRANSFER, category, CategorizationSource.RULE, 0.95, ReviewStatus.NOT_REQUIRED

  transfer_category = next(
      (category for markers, category in _TRANSFER_RULES if any(marker in text for marker in markers)),
      None,
  )
  if transfer_category:
    if direction == Direction.UNKNOWN:
      return TransactionType.UNKNOWN, transfer_category, CategorizationSource.RULE, None, ReviewStatus.NEEDS_REVIEW
    return TransactionType.TRANSFER, transfer_category, CategorizationSource.RULE, 0.95, ReviewStatus.NOT_REQUIRED

  if any(marker in text for marker in _FEE_MARKERS):
    if direction == Direction.DEBIT:
      return TransactionType.FEE, "Fees", CategorizationSource.RULE, 0.95, ReviewStatus.NOT_REQUIRED
    if direction == Direction.UNKNOWN:
      return TransactionType.UNKNOWN, "Fees", CategorizationSource.RULE, None, ReviewStatus.NEEDS_REVIEW

  if any(marker in text for marker in _REFUND_MARKERS):
    if direction == Direction.CREDIT:
      return TransactionType.REFUND, "Refund / Reversal", CategorizationSource.RULE, 0.95, ReviewStatus.NOT_REQUIRED
    return TransactionType.UNKNOWN, "Refund / Reversal", CategorizationSource.RULE, None, ReviewStatus.NEEDS_REVIEW

  matched_category = next(
      (
          category for category, markers in _CATEGORY_RULES
          if any(marker in text for marker in markers)
      ),
      None,
  )
  if matched_category:
    if direction == Direction.DEBIT:
      return TransactionType.EXPENSE, matched_category, CategorizationSource.RULE, 0.9, ReviewStatus.NOT_REQUIRED
    return TransactionType.UNKNOWN, matched_category, CategorizationSource.RULE, None, ReviewStatus.NEEDS_REVIEW

  if any(marker in text for marker in _TRANSFER_MARKERS):
    return TransactionType.UNKNOWN, "Personal Transfer", CategorizationSource.UNKNOWN, None, ReviewStatus.NEEDS_REVIEW

  if direction == Direction.UNKNOWN:
    if any(marker in text for marker in ("SALARY", "PAYROLL")):
      return TransactionType.UNKNOWN, "Salary / Income", CategorizationSource.RULE, None, ReviewStatus.NEEDS_REVIEW
    if any(marker in text for marker in ("INTEREST", "DIVIDEND")):
      return TransactionType.UNKNOWN, "Interest / Dividend Received", CategorizationSource.RULE, None, ReviewStatus.NEEDS_REVIEW
    return TransactionType.UNKNOWN, "Other", CategorizationSource.UNKNOWN, None, ReviewStatus.NEEDS_REVIEW

  if direction == Direction.CREDIT:
    if any(marker in text for marker in ("SALARY", "PAYROLL")):
      return TransactionType.INCOME, "Salary / Income", CategorizationSource.RULE, 0.95, ReviewStatus.NOT_REQUIRED
    if any(marker in text for marker in ("INTEREST", "DIVIDEND")):
      return TransactionType.INCOME, "Interest / Dividend Received", CategorizationSource.RULE, 0.9, ReviewStatus.NOT_REQUIRED
    return TransactionType.UNKNOWN, "Unknown / Review Required", CategorizationSource.UNKNOWN, None, ReviewStatus.NEEDS_REVIEW

  return TransactionType.UNKNOWN, "Other", CategorizationSource.UNKNOWN, None, ReviewStatus.NEEDS_REVIEW


def infer_transaction_type(
    category: str, direction: Direction, description: str
) -> TransactionType:
  if direction == Direction.UNKNOWN or category == "Unknown / Review Required":
    return TransactionType.UNKNOWN
  if category in _MOVEMENT_CATEGORIES:
    return TransactionType.TRANSFER
  if direction == Direction.DEBIT:
    if category == "Fees":
      return TransactionType.FEE
    if category in _INCOME_CATEGORIES or category == "Refund / Reversal":
      return TransactionType.UNKNOWN
    return TransactionType.EXPENSE
  if category == "Refund / Reversal" or any(
      marker in normalize_description(description) for marker in _REFUND_MARKERS
  ):
    return TransactionType.REFUND if category == "Refund / Reversal" else TransactionType.UNKNOWN
  return TransactionType.INCOME
