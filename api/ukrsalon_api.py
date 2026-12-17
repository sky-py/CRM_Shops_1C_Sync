"""The API of the Ukrsalon shop (OpenCart, the shop's own extension; before the move the shop was on InSales).
Description of the API: <shop>/api/docs. Every request carries the key of the shop's API user `ukrsalon`:
Authorization: Bearer <key>. The shop also SENDS every new order itself (start_in_server.py, /ukrsalon_orders)."""

import httpx
from retry import retry


REQUEST_TIMEOUT = httpx.Timeout(10.0, connect=3.0)
ORDERS_PER_PAGE = 50
STOP_TRIES_AFTER_DELAY_SEC = 60


class UkrsalonShop:
    def __init__(self, api_url: str, api_key: str):
        if not api_url or not api_key:
            raise ValueError('Environment variables UKRSALON_API_URL and UKRSALON_API_KEY are not set')
        self.api_url = api_url.rstrip('/')
        self.headers = {'Authorization': f'Bearer {api_key}', 'Accept': 'application/json'}

    async def get_orders(self, page: int = 1, date_from: str | None = None) -> list[dict]:
        """One page of orders, the newest first. Not tried again: the caller asks again in a minute."""
        params = {'limit': ORDERS_PER_PAGE, 'page': page}
        if date_from:
            params['date_from'] = date_from
        async with httpx.AsyncClient(headers=self.headers, timeout=REQUEST_TIMEOUT) as client:
            r = await client.get(f'{self.api_url}/orders', params=params)
        r.raise_for_status()
        return r.json()['data']

    @retry(stop_after_delay=STOP_TRIES_AFTER_DELAY_SEC)
    async def _request(self, method: str, route: str, json_data: dict | None = None) -> httpx.Response:
        """The shop's answer, a refusal (4xx) too: asking again would not change it. No answer, 5xx and 429 are
        tried again."""
        async with httpx.AsyncClient(headers=self.headers, timeout=REQUEST_TIMEOUT) as client:
            r = await client.request(method, f'{self.api_url}{route}', json=json_data)
        if r.status_code >= 500 or r.status_code == 429:
            r.raise_for_status()
        return r

    async def get_order(self, order_id: int | str) -> dict | None:
        """The order with its history of statuses; None when the shop has no such order"""
        r = await self._request('GET', f'/orders/{order_id}')
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()['data']

    async def update_order(
        self, order_id: int | str, status_id: int | None = None, paid: bool | None = None, comment: str = ''
    ) -> dict:
        """A new status (as if it was set in the shop's admin panel; the buyer gets no letter) and / or the mark
        paid / not paid — only what is given. Returns the order."""
        data: dict = {}
        if status_id is not None:
            data['status_id'] = status_id
        if paid is not None:
            data['paid'] = paid
        if not data:
            raise ValueError('update_order: neither status_id nor paid is given')
        if comment:
            data['comment'] = comment
        r = await self._request('PATCH', f'/orders/{order_id}', data)
        r.raise_for_status()
        return r.json()['data']
