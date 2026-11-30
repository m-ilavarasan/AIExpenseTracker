from app import _load_page_context, _render_reports, _show_pending_notices

_, _, transactions, _ = _load_page_context()
_show_pending_notices()
_render_reports(transactions)
