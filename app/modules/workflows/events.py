"""Start events currently emitted by RHV operational endpoints."""

WORKFLOW_EVENTS = {
    "stock_request.submitted": ("A stock request is submitted", "stock_request"),
    "purchase_request.submitted": ("A purchase request is submitted", "purchase_request"),
    "purchase_order.prepared": ("A purchase order is prepared", "purchase_order"),
    "goods_receipt.submitted": ("A goods receipt is submitted", "goods_receipt"),
    "supplier_bill.matched": ("A supplier bill is matched to received goods", "supplier_bill"),
    "expense_entry.submitted": ("An expense is submitted for review", "expense_entry"),
    "leave_request.submitted": ("A leave request is submitted", "leave_request"),
    "stock_count.submitted": ("A stock count is submitted", "stock_count"),
    "stock_adjustment.prepared": ("A stock adjustment is prepared", "stock_adjustment"),
    "stock_transfer.prepared": ("A stock transfer is prepared", "stock_transfer"),
    "pharmacy_return.prepared": ("A pharmacy return is prepared", "pharmacy_return"),
    "import_batch.confirmed": ("An upload is confirmed for processing", "import_batch"),
}
