from collections import defaultdict
from datetime import date

from expense_tracker.domain.models import Direction, ReviewStatus, Transaction, TransactionType
from expense_tracker.domain.money import minor_unit_exponent, to_major_units


def is_spending_transaction(transaction: Transaction) -> bool:
  return (
      transaction.direction == Direction.DEBIT
      and transaction.transaction_type in (
          TransactionType.EXPENSE,
          TransactionType.FEE,
          TransactionType.TRANSFER,
          TransactionType.ADJUSTMENT,
      )
      and transaction.review_status not in (
          ReviewStatus.NEEDS_REVIEW, ReviewStatus.DUPLICATE_CANDIDATE
      )
  )


def amount_major(transaction: Transaction) -> float:
  return float(to_major_units(transaction.amount_minor, transaction.currency))


def spending_context(transactions: list[Transaction]) -> dict:
  expenses = [
      transaction for transaction in transactions
      if is_spending_transaction(transaction)
  ]
  category_totals: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
  monthly_totals: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
  merchant_totals: dict[str, list[int]] = defaultdict(lambda: [0, 0])
  for transaction in expenses:
    amount = transaction.amount_minor
    category = transaction.category or "Unknown / Review Required"
    category_totals[(category, transaction.currency)][0] += amount
    category_totals[(category, transaction.currency)][1] += 1
    month = transaction.transaction_date.strftime("%Y-%m")
    monthly_totals[(month, transaction.currency)][0] += amount
    monthly_totals[(month, transaction.currency)][1] += 1
    merchant = transaction.merchant or "UNKNOWN"
    merchant_totals[(merchant, transaction.currency)][0] += amount
    merchant_totals[(merchant, transaction.currency)][1] += 1

  return {
      "expense_total_minor": sum(row.amount_minor for row in expenses),
      "expense_count": len(expenses),
      "category_totals": [
          {"category": category, "currency": currency, "minor_unit_exponent": minor_unit_exponent(currency), "total_minor": values[0], "transactions": values[1]}
          for (category, currency), values in sorted(category_totals.items(), key=lambda item: (-item[1][0], item[0]))
      ],
      "monthly_totals": [
          {"month": month, "currency": currency, "minor_unit_exponent": minor_unit_exponent(currency), "total_minor": values[0], "transactions": values[1]}
          for (month, currency), values in sorted(monthly_totals.items())
      ],
      "top_merchants": [
          {"merchant": merchant, "currency": currency, "minor_unit_exponent": minor_unit_exponent(currency), "total_minor": values[0], "transactions": values[1]}
          for (merchant, currency), values in sorted(merchant_totals.items(), key=lambda item: (-item[1][0], item[0]))[:20]
      ],
      "review_count": sum(row.review_status.value in ("needs_review", "duplicate_candidate") for row in transactions),
      "unclassified_count": sum(
          row.transaction_type == TransactionType.UNKNOWN
          for row in transactions
      ),
  }


def query_local_aggregates(
    transactions: list[Transaction],
    tool: str,
    start_date: date | None = None,
    end_date: date | None = None,
    category: str | None = None,
    currency: str | None = None,
    limit: int = 20,
) -> dict:
  if tool not in {"overall_spending", "category_totals", "monthly_totals", "top_categories"}:
    raise ValueError("Unsupported spending query.")
  if start_date and end_date and start_date > end_date:
    raise ValueError("The start date must not be after the end date.")
  if limit < 1 or limit > 20:
    raise ValueError("Result limit must be between 1 and 20.")
  filtered = [
      row for row in transactions
      if is_spending_transaction(row)
      and (start_date is None or row.transaction_date >= start_date)
      and (end_date is None or row.transaction_date <= end_date)
      and (category is None or row.category == category)
      and (currency is None or row.currency == currency.upper())
  ]
  uncertain = [
      row for row in transactions
      if (
          row.transaction_type == TransactionType.UNKNOWN
          or row.review_status in (
              ReviewStatus.NEEDS_REVIEW, ReviewStatus.DUPLICATE_CANDIDATE
          )
      )
      and (start_date is None or row.transaction_date >= start_date)
      and (end_date is None or row.transaction_date <= end_date)
      and (currency is None or row.currency == currency.upper())
      and (category is None or row.category == category)
  ]
  context = spending_context(filtered)
  data_quality = {
      "transactions_needing_review": len(uncertain),
      "uncategorized_debit_count": sum(
          row.direction == Direction.DEBIT
          and row.transaction_type == TransactionType.UNKNOWN
          for row in uncertain
      ),
      "uncategorized_credit_count": sum(
          row.direction == Direction.CREDIT
          and row.transaction_type == TransactionType.UNKNOWN
          for row in uncertain
      ),
  }
  if tool == "overall_spending":
    totals: dict[str, int] = defaultdict(int)
    for row in filtered:
      totals[row.currency] += row.amount_minor
    return {
        "tool": tool,
        "result": [
            {"currency": code, "minor_unit_exponent": minor_unit_exponent(code), "total_minor": amount}
            for code, amount in sorted(totals.items())
        ],
        "count": len(filtered),
        "data_quality": data_quality,
    }
  if tool == "monthly_totals":
    return {"tool": tool, "result": context["monthly_totals"][:limit], "count": len(filtered), "data_quality": data_quality}
  rows = context["category_totals"]
  return {"tool": tool, "result": rows[:limit], "count": len(filtered), "data_quality": data_quality}


def recurring_candidates(transactions: list[Transaction]) -> list[dict]:
  grouped: dict[tuple[str, str, str], list[Transaction]] = defaultdict(list)
  for transaction in transactions:
    if (
        transaction.direction == Direction.DEBIT
        and transaction.transaction_type == TransactionType.EXPENSE
        and transaction.review_status not in (
            ReviewStatus.NEEDS_REVIEW,
            ReviewStatus.DUPLICATE_CANDIDATE,
        )
    ):
      grouped[(transaction.merchant or "", transaction.currency, transaction.category or "")].append(transaction)
  candidates = []
  for (merchant, currency, category), rows in grouped.items():
    rows.sort(key=lambda row: row.transaction_date)
    if len(rows) < 3:
      continue
    gaps = [(right.transaction_date - left.transaction_date).days for left, right in zip(rows, rows[1:])]
    plausible = [gap for gap in gaps if 6 <= gap <= 400]
    if len(plausible) < 2:
      continue
    average_gap = round(sum(plausible) / len(plausible))
    if max(plausible) - min(plausible) > max(10, average_gap * 0.35):
      continue
    amounts = [row.amount_minor for row in rows]
    median_amount = sorted(amounts)[len(amounts) // 2]
    if median_amount <= 0 or (max(amounts) - min(amounts)) / median_amount > 0.35:
      continue
    candidates.append({
        "merchant": merchant, "currency": currency, "category": category,
        "cadence_days": average_gap, "last_occurrence": rows[-1].transaction_date.isoformat(),
        "amount_min_minor": min(amounts), "amount_max_minor": max(amounts),
        "occurrences": len(rows), "confidence": "heuristic",
    })
  return candidates
