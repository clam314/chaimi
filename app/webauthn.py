"""
通行密钥（Passkey / WebAuthn Level 2 & 3）：挑战发放、域名与来源核对、CBOR/COSE 公钥解析及签名校验。

服务端不保存任何私钥或口令，只保存凭证编号（credential_id）和 DER SubjectPublicKeyInfo 公钥。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import struct
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from starlette.requests import Request

from app.config import Settings

RP_NAME = "柴米记账"
VALID_TRANSPORTS = ("internal", "hybrid", "usb", "nfc", "ble")

# 常见密码管理器的 AAGUID，用来把冷冰冰的密钥显示成家人看得懂的名字；认不出的退回当前浏览器设备名
KNOWN_AAGUIDS: dict[str, str] = {
    "fbfc3007-154e-4ecc-8c0b-6e020557d7bd": "iCloud 钥匙串",
    "dd4ec289-e01d-41c9-bb89-70fa845d4bf2": "iCloud 钥匙串",
    "00000000-0000-0000-0000-000000000000": "",
    "ea9b8d66-4d01-1d21-3ce4-b6b48cb575d4": "Google 密码管理器",
    "adce0002-35bc-c60a-648b-0b25f1f05503": "Chrome 通行密钥",
    "08987058-cadc-4b81-b6e1-30de50dcbe96": "Windows Hello",
    "9ddd1817-af5a-4672-a2b9-3e3dd95000a9": "Windows Hello",
    "6028b017-b1d4-4c02-b4b3-afcdafc96bb2": "Windows Hello",
    "bada5566-a7aa-401f-bd96-45619a55120d": "1Password",
    "d548826e-79b4-db40-a3d8-11116f7e8349": "Bitwarden",
    "531126d6-e717-415c-9320-3d9aa6981239": "Dashlane",
    "f3809540-7f14-49c1-a8b3-8f813b225541": "Enpass",
    "fdb141b2-5d84-443e-8a35-4698c205a502": "KeePassXC",
    "0ea242b4-43c4-4a1b-8b17-dd6d0b6baec6": "Keeper",
    "50726f74-6f6e-5061-7373-50726f746f6e": "Proton Pass",
}


class WebAuthnError(ValueError):
    """通行密钥校验未通过，文案可直接返回给前端展示。"""


def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64u_decode(text: Any) -> bytes:
    if not isinstance(text, str) or not text or not text.isascii():
        raise WebAuthnError("通行密钥凭证编码无效")
    # 标准 Base64URL 只允许字母、数字、- 和 _（兼容末尾可能带上的 =）
    clean = text.rstrip("=")
    if any(not (c.isalnum() or c in "-_") for c in clean) or len(clean) % 4 == 1:
        raise WebAuthnError("通行密钥凭证编码无效")
    padded = clean + "=" * (-len(clean) % 4)
    try:
        return base64.urlsafe_b64decode(padded)
    except ValueError as exc:
        raise WebAuthnError("通行密钥凭证编码无效") from exc


# === 来源（Origin）与域名（RP ID）检查 ===


@dataclass(frozen=True)
class OriginInfo:
    available: bool
    rp_id: str = ""
    origin: str = ""
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"available": self.available, "rp_id": self.rp_id, "reason": self.reason}


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def _is_trusted_proxy(request: Request) -> bool:
    """直连方是本机或内网（反向代理、Docker 网关）时，才采信 X-Forwarded-* 头。"""
    host = request.client.host if request.client else ""
    if not host:
        return True
    try:
        ip = ipaddress.ip_address(host.strip().split("%")[0])
    except ValueError:
        return True
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return not ip.is_global


def _normalize_origin_url(url: str, *, allow_path: bool = False) -> tuple[str, str, str]:
    """解析并返回 (规范化 origin, scheme, hostname)；不合法返回空三元组。"""
    try:
        parts = urlsplit(url.strip())
        scheme = parts.scheme.lower()
        hostname = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return "", "", ""
    if scheme not in ("http", "https") or not hostname:
        return "", "", ""
    if not allow_path and (parts.path not in ("", "/") or parts.query or parts.fragment):
        return "", "", ""
    if ":" in hostname and not hostname.startswith("["):
        host_expr = f"[{hostname}]"
    else:
        host_expr = hostname
    default_port = 443 if scheme == "https" else 80
    netloc = host_expr if port in (None, default_port) else f"{host_expr}:{port}"
    return f"{scheme}://{netloc}", scheme, hostname


def _proxy_hides_host(req_host: str) -> bool:
    """网页明明开在域名上，请求里却是 IP 或内部名字：反向代理没把访问的域名传过来（Nginx 默认就不传）。"""
    return bool(req_host) and (_is_ip(req_host) or "." not in req_host)


HOST_HIDDEN = "反向代理没有把访问的域名传过来，暂时用不了通行密钥。用 Nginx 的话，加上 proxy_set_header Host $host; 再重新加载配置"


def _request_host_name(request: Request, trusted_proxy: bool) -> str:
    forwarded = request.headers.get("X-Forwarded-Host") if trusted_proxy else ""
    raw_host = forwarded or request.headers.get("Host") or request.url.netloc
    raw_host = raw_host.split(",")[0].strip()
    if not raw_host:
        return ""
    try:
        return (urlsplit(f"http://{raw_host}").hostname or "").lower()
    except ValueError:
        return ""


def _requested_origin(request: Request, trusted_proxy: bool) -> tuple[str, str, str]:
    """按请求头还原对方访问的网址，返回 (origin, scheme, hostname)。"""

    def forwarded(name: str) -> str:
        return request.headers.get(name, "").split(",")[0].strip() if trusted_proxy else ""

    scheme = forwarded("X-Forwarded-Proto") or request.url.scheme
    host = forwarded("X-Forwarded-Host") or request.headers.get("Host", "").strip() or request.url.netloc
    return _normalize_origin_url(f"{scheme.lower()}://{host}")


def public_origin(request: Request, settings: Settings) -> str:
    """助理连过来用的网址，MCP 和登录授权拿它当自己的地址。反向代理没说是 https 的，看 .env 里写明的完整地址。"""
    origin, _, hostname = _requested_origin(request, _is_trusted_proxy(request))
    pinned, _, pinned_host = _normalize_origin_url(settings.webauthn_origin)
    return pinned if pinned_host and pinned_host == hostname else origin


def inspect_origin(request: Request, settings: Settings) -> OriginInfo:
    """
    判断当前访问地址能不能用通行密钥，以及对应的 rp_id 与 expected_origin。

    浏览器 POST 请求自带 Origin 头（即使 Nginx 漏传了非 443 端口号，Origin 里也完整保留）；
    同源 GET 请求在反代漏配 X-Forwarded-Proto 时，也可由同域名的 Referer 还原真实协议与端口。
    """
    trusted = _is_trusted_proxy(request)
    req_host = _request_host_name(request, trusted)
    raw_origin = request.headers.get("Origin", "").strip()
    # .env 里写明了完整地址时，和它一致就行，不用再看反向代理传来的域名
    pinned_origin, _, pinned_host = _normalize_origin_url(settings.webauthn_origin)
    if raw_origin and raw_origin != "null":
        origin, scheme, hostname = _normalize_origin_url(raw_origin)
        if not origin:
            return OriginInfo(False, reason="请求来源（Origin）格式不正确")
        if req_host and hostname != req_host and origin != pinned_origin:
            return OriginInfo(False, reason=HOST_HIDDEN if _proxy_hides_host(req_host) else "请求来源与当前访问域名不一致")
    else:
        origin = scheme = hostname = ""
        raw_referer = request.headers.get("Referer", "").strip()
        if raw_referer:
            ref_origin, ref_scheme, ref_host = _normalize_origin_url(raw_referer, allow_path=True)
            if ref_origin and (not req_host or ref_host == req_host or ref_origin == pinned_origin):
                origin, scheme, hostname = ref_origin, ref_scheme, ref_host
            elif ref_scheme == "https" and _proxy_hides_host(req_host):
                return OriginInfo(False, reason=HOST_HIDDEN)
        if not origin:
            origin, scheme, hostname = _requested_origin(request, trusted)
            if not origin:
                return OriginInfo(False, reason="无法识别当前访问地址")

    if _is_ip(hostname):
        return OriginInfo(False, reason="当前通过 IP 地址访问，浏览器不支持通行密钥，请改用 HTTPS 域名")
    if hostname != "localhost" and scheme != "https":
        return OriginInfo(False, reason="当前未启用 HTTPS，浏览器不支持通行密钥，请通过 https:// 域名访问")
    if hostname != "localhost" and "." not in hostname:
        return OriginInfo(False, reason="通行密钥需要正式域名（或本机 localhost），不支持内网短主机名")

    if pinned_origin and origin != pinned_origin:
        return OriginInfo(False, rp_id=settings.effective_rp_id or pinned_host, reason=f"请从 {pinned_origin} 访问以使用通行密钥")

    locked_rp = settings.effective_rp_id
    if locked_rp:
        # .env 显式指定父域名时允许子域名共用；自动锁定的域名要求精确一致
        matches = hostname == locked_rp or (bool(settings.env_rp_id) and hostname.endswith(f".{locked_rp}"))
        if not matches:
            scheme_hint = "http" if locked_rp == "localhost" else "https"
            return OriginInfo(False, rp_id=locked_rp, reason=f"通行密钥已绑定域名 {locked_rp}，请从 {scheme_hint}://{locked_rp} 访问")
        return OriginInfo(True, rp_id=locked_rp, origin=origin)

    return OriginInfo(True, rp_id=hostname, origin=origin)


# === 一次性挑战（Challenge）管理 ===


@dataclass(frozen=True)
class ChallengeRecord:
    purpose: str  # setup | invite | add | login
    rp_id: str
    origin: str
    expires_at: float
    user_id: int | None = None
    user_name: str = ""
    user_handle: bytes = b""
    invite_token: str = ""
    source: str = ""  # 哪里来的请求，见 auth.client_source


class ChallengeStore:
    """
    内存里保存待完成的 WebAuthn 随机挑战：5 分钟过期，取出即删，防止任何重放。

    没登录也能领登录挑战，所以每个来源只留最近的一批：有人不停地领，挤掉的是他自己的，家人正在进行的登录不受影响。
    """

    TTL_SECONDS = 300.0
    MAX_TRACKED = 2000
    MAX_PER_SOURCE = 30

    def __init__(self) -> None:
        self._items: dict[str, ChallengeRecord] = {}

    def _prune(self, now: float, source: str) -> None:
        expired = [k for k, v in self._items.items() if v.expires_at <= now]
        for k in expired:
            self._items.pop(k, None)
        same = [k for k, v in self._items.items() if v.source == source]
        for k in same[: max(0, len(same) - self.MAX_PER_SOURCE + 1)]:
            self._items.pop(k)
        while len(self._items) >= self.MAX_TRACKED:
            self._items.pop(next(iter(self._items)))

    def issue(
        self,
        purpose: str,
        *,
        rp_id: str,
        origin: str,
        user_id: int | None = None,
        user_name: str = "",
        user_handle: bytes = b"",
        invite_token: str = "",
        source: str = "",
    ) -> str:
        now = time.monotonic()
        self._prune(now, source)
        challenge = b64u_encode(secrets.token_bytes(32))
        self._items[challenge] = ChallengeRecord(
            purpose=purpose,
            rp_id=rp_id,
            origin=origin,
            expires_at=now + self.TTL_SECONDS,
            user_id=user_id,
            user_name=user_name,
            user_handle=user_handle,
            invite_token=invite_token,
            source=source,
        )
        return challenge

    def consume(self, challenge: Any, purpose: str) -> ChallengeRecord:
        if not isinstance(challenge, str) or not challenge:
            raise WebAuthnError("验证请求缺少挑战值，请重试")
        record = self._items.pop(challenge, None)
        if not record or record.expires_at <= time.monotonic() or record.purpose != purpose:
            raise WebAuthnError("验证超时或已失效，请再点一次")
        return record


# === 最小完备 CBOR 解码（RFC 8949 定长编码） ===


def _cbor_uint(data: bytes, offset: int, info: int) -> tuple[int, int]:
    if info < 24:
        return info, offset
    sizes = {24: 1, 25: 2, 26: 4, 27: 8}
    size = sizes.get(info)
    if size is None or offset + size > len(data):
        raise WebAuthnError("通行密钥 CBOR 数据损坏")
    return int.from_bytes(data[offset : offset + size], "big"), offset + size


def cbor_decode_from(data: bytes, offset: int = 0, depth: int = 0) -> tuple[Any, int]:
    if depth > 8 or offset >= len(data):
        raise WebAuthnError("通行密钥 CBOR 结构超出限制")
    head = data[offset]
    major, info = head >> 5, head & 0x1F
    pos = offset + 1

    if major == 0:
        return _cbor_uint(data, pos, info)
    if major == 1:
        val, pos = _cbor_uint(data, pos, info)
        return -1 - val, pos
    if major == 2:
        length, pos = _cbor_uint(data, pos, info)
        if pos + length > len(data):
            raise WebAuthnError("通行密钥二进制字段长度越界")
        return bytes(data[pos : pos + length]), pos + length
    if major == 3:
        length, pos = _cbor_uint(data, pos, info)
        if pos + length > len(data):
            raise WebAuthnError("通行密钥文本字段长度越界")
        try:
            return data[pos : pos + length].decode("utf-8"), pos + length
        except UnicodeDecodeError as exc:
            raise WebAuthnError("通行密钥文本不是合法的 UTF-8") from exc
    if major == 4:
        items = []
        if info == 31:
            while True:
                if pos >= len(data) or len(items) >= 256:
                    raise WebAuthnError("通行密钥不定长数组异常")
                if data[pos] == 0xFF:
                    return items, pos + 1
                item, pos = cbor_decode_from(data, pos, depth + 1)
                items.append(item)
        length, pos = _cbor_uint(data, pos, info)
        if length > 256:
            raise WebAuthnError("通行密钥数组过长")
        for _ in range(length):
            item, pos = cbor_decode_from(data, pos, depth + 1)
            items.append(item)
        return items, pos
    if major == 5:
        mapping: dict[Any, Any] = {}
        if info == 31:
            while True:
                if pos >= len(data) or len(mapping) >= 256:
                    raise WebAuthnError("通行密钥不定长键值表异常")
                if data[pos] == 0xFF:
                    return mapping, pos + 1
                key, pos = cbor_decode_from(data, pos, depth + 1)
                val, pos = cbor_decode_from(data, pos, depth + 1)
                if not isinstance(key, (int, str, bytes)):
                    raise WebAuthnError("通行密钥键值类型不支持")
                mapping[key] = val
        length, pos = _cbor_uint(data, pos, info)
        if length > 256:
            raise WebAuthnError("通行密钥键值表过长")
        for _ in range(length):
            key, pos = cbor_decode_from(data, pos, depth + 1)
            val, pos = cbor_decode_from(data, pos, depth + 1)
            if not isinstance(key, (int, str, bytes)):
                raise WebAuthnError("通行密钥键值类型不支持")
            mapping[key] = val
        return mapping, pos
    if major == 6:
        _, pos = _cbor_uint(data, pos, info)
        return cbor_decode_from(data, pos, depth + 1)
    if major == 7:
        if info == 20:
            return False, pos
        if info == 21:
            return True, pos
        if info in (22, 23):
            return None, pos
        if info == 24 and pos + 1 <= len(data):
            return data[pos], pos + 1
        for code, fmt, size in ((25, ">e", 2), (26, ">f", 4), (27, ">d", 8)):
            if info == code and pos + size <= len(data):
                return struct.unpack(fmt, data[pos : pos + size])[0], pos + size
    raise WebAuthnError("不支持的通行密钥 CBOR 类型")


# === COSE 公钥转换与签名验证 ===


def _is_exact_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _cose_to_spki(cose: Any) -> tuple[bytes, int]:
    """把 COSE_Key 转为标准 DER SubjectPublicKeyInfo 字节串，并校验曲线点/模数合法性。"""
    if not isinstance(cose, dict):
        raise WebAuthnError("通行密钥公钥结构无效")
    kty, alg = cose.get(1), cose.get(3)
    if not (_is_exact_int(kty) and _is_exact_int(alg)):
        raise WebAuthnError("通行密钥公钥缺少算法标识")

    pub: Any
    try:
        if kty == 2 and alg == -7 and cose.get(-1) == 1:  # ES256 (P-256)
            x, y = cose.get(-2), cose.get(-3)
            if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == 32 and len(y) == 32):
                raise WebAuthnError("椭圆曲线公钥坐标长度错误")
            nums = ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1())
            pub = nums.public_key()
        elif kty == 1 and alg == -8 and cose.get(-1) == 6:  # EdDSA (Ed25519)
            x = cose.get(-2)
            if not (isinstance(x, bytes) and len(x) == 32):
                raise WebAuthnError("Ed25519 公钥长度错误")
            pub = ed25519.Ed25519PublicKey.from_public_bytes(x)
        elif kty == 3 and alg == -257:  # RS256 (2048 ~ 4096 位)
            n, e = cose.get(-1), cose.get(-2)
            if not (isinstance(n, bytes) and isinstance(e, bytes) and 256 <= len(n) <= 513 and 1 <= len(e) <= 8):
                raise WebAuthnError("RSA 公钥长度不在支持范围内")
            e_int = int.from_bytes(e, "big")
            if e_int < 3 or e_int % 2 == 0:
                raise WebAuthnError("RSA 公钥指数无效")
            pub = rsa.RSAPublicNumbers(e_int, int.from_bytes(n, "big")).public_key()
        else:
            raise WebAuthnError("不支持的通行密钥算法，请换用常规设备或系统钥匙串")
    except WebAuthnError:  # 它也是 ValueError，已经说清了原因，别被下面那句笼统的盖掉
        raise
    except ValueError as exc:
        raise WebAuthnError("通行密钥公钥参数无效") from exc

    spki = pub.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return spki, alg


def _verify_signature(spki: bytes, alg: int, signature: bytes, signed_data: bytes) -> None:
    pub = serialization.load_der_public_key(spki)
    try:
        if alg == -7 and isinstance(pub, ec.EllipticCurvePublicKey):
            pub.verify(signature, signed_data, ec.ECDSA(hashes.SHA256()))
        elif alg == -8 and isinstance(pub, ed25519.Ed25519PublicKey):
            pub.verify(signature, signed_data)
        elif alg == -257 and isinstance(pub, rsa.RSAPublicKey):
            pub.verify(signature, signed_data, padding.PKCS1v15(), hashes.SHA256())
        else:
            raise WebAuthnError("通行密钥算法与存储的公钥不匹配")
    except InvalidSignature as exc:
        raise WebAuthnError("通行密钥签名校验未通过") from exc


# === WebAuthn 注册与登录协议流 ===


@dataclass(frozen=True)
class VerifiedRegistration:
    credential_id: str
    public_key: bytes
    alg: int
    sign_count: int
    transports: list[str]
    label: str
    backed_up: bool


@dataclass(frozen=True)
class StoredPasskey:
    id: int
    user_id: int
    credential_id: str
    public_key: bytes
    alg: int
    sign_count: int
    user_handle: bytes


@dataclass(frozen=True)
class VerifiedAuthentication:
    passkey_id: int
    user_id: int
    new_sign_count: int
    backed_up: bool


def build_registration_options(
    *,
    rp_id: str,
    user_handle: bytes,
    user_name: str,
    challenge: str,
    exclude_credential_ids: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "rp": {"name": RP_NAME, "id": rp_id},
        "user": {
            "id": b64u_encode(user_handle),
            "name": user_name,
            "displayName": user_name,
        },
        "challenge": challenge,
        "pubKeyCredParams": [
            {"type": "public-key", "alg": -7},   # ES256 (iPhone / Android / Mac / Windows Hello 首选)
            {"type": "public-key", "alg": -8},   # Ed25519
            {"type": "public-key", "alg": -257}, # RS256 (部分 Windows TPM 兼容)
        ],
        "timeout": 120000,
        "attestation": "none",
        "authenticatorSelection": {
            "residentKey": "required",
            "requireResidentKey": True,
            "userVerification": "required",
        },
        "excludeCredentials": [
            {"type": "public-key", "id": cid} for cid in (exclude_credential_ids or [])
        ],
    }


def build_authentication_options(*, rp_id: str, challenge: str) -> dict[str, Any]:
    return {
        "rpId": rp_id,
        "challenge": challenge,
        "timeout": 120000,
        "userVerification": "required",
    }


def _verify_client_data(raw_b64u: Any, *, expected_type: str, expected_challenge: str, expected_origin: str) -> bytes:
    raw = b64u_decode(raw_b64u)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise WebAuthnError("clientDataJSON 解析失败") from exc
    if not isinstance(data, dict) or data.get("type") != expected_type:
        raise WebAuthnError("通行密钥操作类型不匹配")
    challenge = str(data.get("challenge") or "")
    if not hmac.compare_digest(challenge.encode("utf-8"), expected_challenge.encode("utf-8")):
        raise WebAuthnError("验证挑战值不匹配，请重试")
    if data.get("origin") != expected_origin:
        raise WebAuthnError("请求来源地址与预期不一致")
    if data.get("crossOrigin") is True:
        raise WebAuthnError("不允许跨站框架调用通行密钥")
    return raw


def _verify_auth_data_header(auth_data: bytes, expected_rp_id: str, *, require_attested: bool) -> tuple[int, int]:
    if len(auth_data) < 37:
        raise WebAuthnError("authenticatorData 长度异常")
    expected_hash = hashlib.sha256(expected_rp_id.encode("utf-8")).digest()
    if not hmac.compare_digest(auth_data[:32], expected_hash):
        raise WebAuthnError("通行密钥域名（RP ID）不匹配")
    flags = auth_data[32]
    if not (flags & 0x01):  # UP: User Present
        raise WebAuthnError("未检测到用户在线确认")
    if not (flags & 0x04):  # UV: User Verified (面容 / 指纹 / 设备 PIN)
        raise WebAuthnError("需要完成面容、指纹或锁屏密码验证")
    # BS (0x10, 已云同步备份) 为 1 时，BE (0x08, 允许备份) 必须也为 1
    if (flags & 0x10) and not (flags & 0x08):
        raise WebAuthnError("通行密钥备份状态标志异常")
    if require_attested and not (flags & 0x40):  # AT: Attested Credential Data
        raise WebAuthnError("注册响应缺少公钥凭证数据")
    sign_count = int.from_bytes(auth_data[33:37], "big")
    return flags, sign_count


def extract_challenge(credential: Any) -> str:
    """从前端传回的 credential.response.clientDataJSON 里先取出 challenge，供 ChallengeStore 一次性核销。"""
    if not isinstance(credential, dict) or not isinstance(credential.get("response"), dict):
        raise WebAuthnError("通行密钥响应结构不完整")
    raw = b64u_decode(credential["response"].get("clientDataJSON"))
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise WebAuthnError("clientDataJSON 解析失败") from exc
    if not isinstance(data, dict) or not isinstance(data.get("challenge"), str):
        raise WebAuthnError("clientDataJSON 缺少 challenge")
    return data["challenge"]


def verify_registration(
    credential: Any,
    *,
    expected_challenge: str,
    expected_rp_id: str,
    expected_origin: str,
    fallback_label: str,
) -> VerifiedRegistration:
    if not isinstance(credential, dict) or credential.get("type") != "public-key":
        raise WebAuthnError("不是有效的通行密钥凭证")
    resp = credential.get("response")
    if not isinstance(resp, dict):
        raise WebAuthnError("通行密钥响应缺少 response")

    raw_id = b64u_decode(credential.get("rawId") or credential.get("id"))
    if not 1 <= len(raw_id) <= 1023:
        raise WebAuthnError("通行密钥编号长度不合法")
    if credential.get("id") and b64u_decode(credential["id"]) != raw_id:
        raise WebAuthnError("通行密钥 id 与 rawId 不一致")

    _verify_client_data(
        resp.get("clientDataJSON"),
        expected_type="webauthn.create",
        expected_challenge=expected_challenge,
        expected_origin=expected_origin,
    )

    att_bytes = b64u_decode(resp.get("attestationObject"))
    att_obj, att_end = cbor_decode_from(att_bytes, 0)
    if att_end != len(att_bytes) or not isinstance(att_obj, dict) or not isinstance(att_obj.get("authData"), bytes):
        raise WebAuthnError("attestationObject 解析失败")

    auth_data: bytes = att_obj["authData"]
    flags, sign_count = _verify_auth_data_header(auth_data, expected_rp_id, require_attested=True)
    if len(auth_data) < 55:
        raise WebAuthnError("注册数据不完整")

    aaguid_bytes = auth_data[37:53]
    cred_len = int.from_bytes(auth_data[53:55], "big")
    if cred_len != len(raw_id) or len(auth_data) <= 55 + cred_len:
        raise WebAuthnError("注册凭证编号长度不匹配")
    cred_id_bytes = auth_data[55 : 55 + cred_len]
    if not hmac.compare_digest(cred_id_bytes, raw_id):
        raise WebAuthnError("注册凭证编号不一致")

    cose_key, next_pos = cbor_decode_from(auth_data, 55 + cred_len)
    if flags & 0x80:  # ED: 浏览器可能附加 credProps 等扩展字段
        _, next_pos = cbor_decode_from(auth_data, next_pos)
    if next_pos != len(auth_data):
        raise WebAuthnError("authenticatorData 尾部存在多余字节")

    spki, alg = _cose_to_spki(cose_key)
    aaguid_text = str(uuid.UUID(bytes=aaguid_bytes))
    backed_up = bool(flags & 0x10)
    known = KNOWN_AAGUIDS.get(aaguid_text) or ""
    if known and not backed_up and " · " in fallback_label:
        # 绑定在单台电脑上的密钥（如 Windows Hello），附上浏览器名便于区分不同电脑
        label = f"{known} · {fallback_label.split(' · ', 1)[1]}"
    else:
        label = known or fallback_label or "通行密钥"

    raw_transports = resp.get("transports") if isinstance(resp.get("transports"), list) else credential.get("transports")
    transports = []
    if isinstance(raw_transports, list):
        transports = list(dict.fromkeys(t for t in raw_transports if isinstance(t, str) and t in VALID_TRANSPORTS))

    return VerifiedRegistration(
        credential_id=b64u_encode(cred_id_bytes),
        public_key=spki,
        alg=alg,
        sign_count=sign_count,
        transports=transports,
        label=label[:60],
        backed_up=backed_up,
    )


def verify_authentication(
    credential: Any,
    *,
    expected_challenge: str,
    expected_rp_id: str,
    expected_origin: str,
    lookup_credential: Callable[[str], StoredPasskey | None],
) -> VerifiedAuthentication:
    if not isinstance(credential, dict) or credential.get("type") != "public-key":
        raise WebAuthnError("不是有效的通行密钥凭证")
    resp = credential.get("response")
    if not isinstance(resp, dict):
        raise WebAuthnError("通行密钥响应缺少 response")

    raw_id = b64u_decode(credential.get("rawId") or credential.get("id"))
    if credential.get("id") and b64u_decode(credential["id"]) != raw_id:
        raise WebAuthnError("通行密钥 id 与 rawId 不一致")
    cred_id = b64u_encode(raw_id)

    client_data_bytes = _verify_client_data(
        resp.get("clientDataJSON"),
        expected_type="webauthn.get",
        expected_challenge=expected_challenge,
        expected_origin=expected_origin,
    )

    stored = lookup_credential(cred_id)
    if not stored:
        raise WebAuthnError("找不到这把通行密钥，可能已被删除，请换一种方式或让管理员发链接重新绑定")

    user_handle_raw = resp.get("userHandle")
    if user_handle_raw:
        handle_bytes = b64u_decode(user_handle_raw)
        if handle_bytes and stored.user_handle and not hmac.compare_digest(handle_bytes, stored.user_handle):
            raise WebAuthnError("通行密钥对应的成员身份不匹配")

    auth_data = b64u_decode(resp.get("authenticatorData"))
    flags, sign_count = _verify_auth_data_header(auth_data, expected_rp_id, require_attested=False)

    signature = b64u_decode(resp.get("signature"))
    signed_data = auth_data + hashlib.sha256(client_data_bytes).digest()
    _verify_signature(stored.public_key, stored.alg, signature, signed_data)

    # 云同步密钥（如 iCloud 钥匙串）sign_count 恒为 0；硬件密钥一旦报过正数，后续必须严格递增
    if stored.sign_count > 0 and sign_count <= stored.sign_count:
        raise WebAuthnError("通行密钥使用计数异常，可能存在复制风险，请删除后重新绑定")

    return VerifiedAuthentication(
        passkey_id=stored.id,
        user_id=stored.user_id,
        new_sign_count=max(stored.sign_count, sign_count),
        backed_up=bool(flags & 0x10),  # 刚绑定时可能还没同步到云端，以最近一次为准
    )
