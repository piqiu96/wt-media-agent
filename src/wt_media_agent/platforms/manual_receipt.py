"""Observe the operator's actual request and response on the owned editor."""
from wt_media_agent.platforms.publish import ManualPublishReceipt


def manual_receipt_id(value):
    if type(value) is int:
        value = str(value)
    if (isinstance(value, str) and 1 <= len(value) <= 128
            and value.isascii() and value.isdecimal() and value[0] != '0'):
        return value
    return None


def manual_schedule(value):
    if type(value) is int and 0 <= value <= 253402300740 and value % 60 == 0:
        return value
    return None


def watch_manual_receipt(page, control, *, origin, account_cookies, is_publish, match_request, read_receipt, start):
    from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout

    pending = {}
    eligible = True
    def account():
        # 只在内存中比对原登录态。
        return sorted((cookie['name'], cookie['value']) for cookie in page.context.cookies([origin])
                      if cookie['name'] in account_cookies)

    original_account = account()

    def navigated(frame):
        nonlocal eligible
        if frame == page.main_frame:
            eligible = False

    def requested(request):
        if not is_publish(request) or control.stopped():
            return
        try:
            pending[request] = match_request(request) if eligible and account() == original_account else None
        except (PlaywrightError, ValueError, TypeError):
            pending[request] = None

    def responded(response):
        if response.request not in pending:
            return
        scheduled = pending.pop(response.request)
        try:
            result = read_receipt(response, scheduled)
        except (PlaywrightError, ValueError, TypeError):
            control.on_manual_receipt(None)
            return
        if result is None:
            return
        control.on_manual_receipt(result if isinstance(result, ManualPublishReceipt) else None)

    def failed(request):
        if request in pending:
            pending.pop(request)
            control.on_manual_receipt(None)

    page.on('request', requested)
    page.on('response', responded)
    page.on('requestfailed', failed)
    page.on('framenavigated', navigated)
    try:
        start()
        try:
            while not page.is_closed() and not control.stopped():
                try:
                    page.wait_for_event('close', timeout=1000)
                except PlaywrightTimeout:
                    continue
        except PlaywrightError:
            # 断线只结束监听。原窗口是否关闭由比特端口核验确认。
            pass
        if pending:
            control.on_manual_receipt(None)
    finally:
        page.remove_listener('request', requested)
        page.remove_listener('response', responded)
        page.remove_listener('requestfailed', failed)
        page.remove_listener('framenavigated', navigated)
