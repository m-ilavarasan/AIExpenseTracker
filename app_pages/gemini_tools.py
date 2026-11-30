from app import _load_page_context, _render_ai_tools_page, _show_pending_notices

_, _, transactions, api_key = _load_page_context()
_show_pending_notices()
_render_ai_tools_page(transactions, api_key)
