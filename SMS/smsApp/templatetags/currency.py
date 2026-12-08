from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django import template

register = template.Library()


@register.filter(name="ksh")
def format_ksh(value):
    """Render a Kenyan shilling amount with grouping and two decimals."""
    if value is None or value == "":
        value = 0
    try:
        normalized_value = str(value).replace(",", "")
        amount = Decimal(normalized_value).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, TypeError, ValueError):
        return "Ksh. 0.00"
    return f"Ksh. {amount:,.2f}"
