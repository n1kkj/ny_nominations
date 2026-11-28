import json
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit


class TelegramError(Exception):
    def __init__(self, code: int, retry_after: int = 0) -> None:
        self.code = code
        self.retry_after = retry_after
        super().__init__(f"Telegram вернул ошибку {code}")


class TelegramUnavailable(Exception):
    pass


class TelegramClient:
    host = "api.telegram.org"

    def __init__(self, token: str, proxy_url: str = "") -> None:
        self.token = token
        self.proxy = urlsplit(proxy_url) if proxy_url else None
        if self.proxy and (self.proxy.scheme != "http" or not self.proxy.hostname):
            raise ValueError("TELEGRAM_PROXY_URL должен указывать на HTTP-прокси.")

    def call(self, method: str, **payload: object) -> object:
        if self.proxy:
            connection = HTTPSConnection(self.proxy.hostname, self.proxy.port or 80, timeout=35)
            connection.set_tunnel(self.host, port=443)
        else:
            connection = HTTPSConnection(self.host, timeout=35)

        try:
            connection.request(
                "POST", f"/bot{self.token}/{method}", json.dumps(payload).encode(),
                {"Content-Type": "application/json"},
            )
            body = json.loads(connection.getresponse().read())
            if body["ok"]:
                return body["result"]
            code = body["error_code"]
            retry_after = body.get("parameters", {}).get("retry_after", 0)
        except (HTTPException, OSError, ValueError, KeyError, TypeError, AttributeError):
            raise TelegramUnavailable("Telegram не подтвердил результат запроса") from None
        finally:
            connection.close()
        raise TelegramError(code, retry_after)
