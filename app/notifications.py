"""Общие тексты уведомлений клиенту о статусе оплаты.

Один источник для воркера автономности и синхронного пути `sync_payment`:
переход статуса заказа видит ровно один из них, поэтому дублей быть не
должно, а текст у клиента не зависит от того, кто первым заметил оплату.
"""

PAID_MESSAGE = (
    "Оплата получена — спасибо! Заказ {short} передан в работу. "
    "Изменения согласуйте здесь, их подтвердит менеджер."
)
CANCELLED_MESSAGE = (
    "Платёж по заказу {short} отменён. Заказ можно оплатить заново: {url}"
)
CANCELLED_NO_URL_MESSAGE = (
    "Платёж по заказу {short} отменён. Свяжитесь с менеджером, чтобы оплатить заказ заново."
)


def PAYMENT_RECEIVED_TEXT(order_id: str) -> str:
    """Текст клиенту о полученной оплате заказа."""
    return PAID_MESSAGE.format(short=order_id[:8])


def PAYMENT_CANCELLED_TEXT(order_id: str, url: str | None) -> str:
    """Текст клиенту об отменённом платеже; без ссылки — просьба к менеджеру."""
    if url:
        return CANCELLED_MESSAGE.format(short=order_id[:8], url=url)
    return CANCELLED_NO_URL_MESSAGE.format(short=order_id[:8])