from app import _load_page_context, _render_review_page, _show_pending_notices

_, repository, transactions, _ = _load_page_context()
_show_pending_notices()
_render_review_page(transactions, repository)
