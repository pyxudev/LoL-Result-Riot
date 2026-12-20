"""RiotのWeb API。アカウントの照合、試合結果、履歴の順に使う。"""

import http.client
import json
import re
import threading
import time
from collections import deque
from contextlib import closing
from urllib.parse import quote, urlencode


# Riot ID の # の後にあるタグと、プレイするサーバー名は別。
ROUTES = {
    "JP1": "asia", "KR": "asia", "NA1": "americas", "BR1": "americas",
    "LA1": "americas", "LA2": "americas", "EUW1": "europe", "EUN1": "europe",
    "TR1": "europe", "RU": "europe", "ME1": "europe", "OC1": "sea",
    "SG2": "sea", "TW2": "sea", "VN2": "sea",
}
MATCHES = "/lol/match/v5/matches/"
NETWORK = (OSError, http.client.HTTPException, ValueError, UnicodeError)


class UserError(Exception):
    """画面に出してよい説明だけを入れる。"""


class Missing(UserError):
    pass


class Busy(UserError):
    pass


class Stopped(Exception):
    pass


def validate_key(value):
    if not re.fullmatch(r"RGAPI-[a-zA-Z0-9_-]{10,}", value):
        raise UserError("Riot APIキーの欄に、RGAPI- で始まるキー全体を貼り付けてください。")


def fetch(host, path, headers=None, timeout=9):
    # HTTPSの接続先を固定し、キーをURL・ファイル名・エラー文には含めない。
    with closing(http.client.HTTPSConnection(host, timeout=timeout)) as conn:
        conn.request("GET", path, headers=headers or {})
        response = conn.getresponse()
        if response.status == 200:
            return 200, json.loads(response.read()), None
        return response.status, None, response.getheader("Retry-After")


class Throttle:
    """ウィンドウを開いている間は、プレビューと自動通知で利用枠を共有する。"""

    def __init__(self):
        self.recent = deque()
        self.after = 0
        self.lock = threading.Lock()

    def take(self, stop, status):
        while not stop.is_set():
            with self.lock:
                now = time.monotonic()
                while self.recent and now - self.recent[0] >= 121:
                    self.recent.popleft()
                ready = self.after
                if len(self.recent) >= 90:
                    ready = max(ready, self.recent[0] + 121)
                if ready <= now:
                    self.recent.append(now)
                    self.after = now + .13
                    return
            if ready - now > 1:
                status(f"Riotの利用制限に合わせて約{int(ready - now) + 1}秒待っています。")
            stop.wait(ready - now)
        raise Stopped

    def delay(self, seconds):
        with self.lock:
            self.after = max(self.after, time.monotonic() + seconds)


LIMIT = Throttle()


class Riot:
    def __init__(self, token, platform, stop, status):
        token = token.strip()
        validate_key(token)
        self.platform = platform
        self.host = ROUTES[platform] + ".api.riotgames.com"
        self.headers = {"X-Riot-Token": token, "Accept": "application/json"}
        self.stop, self.status = stop, status

    def get(self, path):
        for attempt in range(3):
            LIMIT.take(self.stop, self.status)
            try:
                code, data, retry_after = fetch(self.host, path, self.headers)
            except NETWORK:
                code = 503
            if code == 200:
                return data
            if code in (401, 403):
                raise UserError(f"Riotがキーを受け付けませんでした（{code}）。期限と権限を確認し、新しいキーに貼り替えてください。")
            if code == 404:
                raise Missing("指定したデータがRiotで見つかりません。")
            if code == 429:
                try:
                    seconds = max(1, int(retry_after))
                except (TypeError, ValueError):
                    seconds = 15
                LIMIT.delay(seconds + 1)
            elif code >= 500 or code == 408:
                if self.stop.wait(1 + 2 * attempt):
                    raise Stopped
            else:
                raise UserError(f"Riot APIでエラーが出ました（HTTP {code}）。Riot IDとサーバーを確認してください。")
        raise Busy("Riot APIの応答を取得できませんでした。時間をおいて再度お試しください。")

    def accounts(self, players):
        # 自分を先頭に、表示名とRiotのプレイヤー識別子（PUUID）を結び付ける。
        roster = {}
        for i, (name, display) in enumerate(players.items()):
            game_name, tag = name.split("#")
            where = "自分" if i == 0 else f"友人の{i}人目"
            self.status(f"{where}のRiot IDを照合しています。")
            try:
                data = self.get("/riot/account/v1/accounts/by-riot-id/"
                                + quote(game_name, safe="") + "/" + quote(tag, safe=""))
            except Missing:
                raise UserError(f"{where}のRiot IDが見つかりません。名前と # の後のタグを確認してください。") from None
            if not isinstance(data, dict) or not data.get("puuid"):
                raise UserError("Riotのアカウント情報が不足しています。")
            if data["puuid"] in roster:
                raise UserError(f"{where}と同じアカウントが既に登録されています。")
            roster[data["puuid"]] = display
        return roster

    def ids(self, puuid):
        # 履歴は必要な分だけページ単位で取得。常時巡回はしない。
        seen = set()
        for start in range(0, 1000, 50):
            query = urlencode({"start": start, "count": 50})
            ids = self.get(MATCHES + "by-puuid/" + quote(puuid, safe="") + "/ids?" + query)
            if not isinstance(ids, list):
                raise UserError("履歴の形式を確認できません。")
            for match_id in ids:
                if (isinstance(match_id, str) and match_id.startswith(self.platform + "_")
                        and match_id not in seen):
                    seen.add(match_id)
                    yield match_id
            if len(ids) < 50:
                break

    def match(self, match_id):
        match = self.get(MATCHES + quote(match_id, safe=""))
        if (not isinstance(match, dict) or match.get("metadata", {}).get("matchId") != match_id
                or not isinstance(match.get("info"), dict)):
            raise Busy("Riotの試合データがまだ揃っていません。")
        return match["info"]


def champions(folder):
    """公式データから日本語名を読み、通信できない日は前回の辞書を使う。"""
    cache = folder / "champions-ja.json"
    old = {}
    try:
        old = json.loads(cache.read_text(encoding="utf-8"))
        if time.time() - cache.stat().st_mtime < 86400:
            return old
    except (OSError, ValueError):
        pass
    try:
        host = "ddragon.leagueoflegends.com"
        version = fetch(host, "/realms/jp.json", timeout=4)[1]["n"]["champion"]
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            return old
        data = fetch(host, f"/cdn/{version}/data/ja_JP/champion.json", timeout=5)[1]
        mapping = {str(v["key"]): v["name"] for v in data["data"].values()}
        if mapping:
            cache.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")
            return mapping
    except (OSError, http.client.HTTPException, ValueError, TypeError, AttributeError, KeyError):
        pass
    return old
