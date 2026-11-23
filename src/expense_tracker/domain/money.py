from decimal import Decimal, InvalidOperation

_ZERO_DECIMAL_CURRENCIES = {"BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF"}
_THREE_DECIMAL_CURRENCIES = {"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"}


def minor_unit_exponent(currency: str) -> int:
  code = currency.upper()
  if code in _ZERO_DECIMAL_CURRENCIES:
    return 0
  if code in _THREE_DECIMAL_CURRENCIES:
    return 3
  return 2


def parse_minor_units(value: object, currency: str) -> int:
  text = str(value).strip().replace(",", "").replace("₹", "").replace("$", "")
  if not text:
    return 0
  try:
    amount = Decimal(text)
  except InvalidOperation as error:
    raise ValueError("An amount value could not be parsed.") from error
  if not amount.is_finite():
    raise ValueError("An amount value must be finite.")
  if amount < 0:
    amount = abs(amount)
  exponent = minor_unit_exponent(currency)
  scale = Decimal(10) ** exponent
  minor_units = int((amount * scale).quantize(Decimal("1")))
  if Decimal(minor_units) / scale != amount:
    raise ValueError("An amount has more decimal places than its currency supports.")
  return minor_units


def to_major_units(amount_minor: int, currency: str) -> Decimal:
  return Decimal(amount_minor) / (Decimal(10) ** minor_unit_exponent(currency))
