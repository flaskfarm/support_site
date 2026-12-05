# python 기본
import os
import re
import time
import socket
import traceback
import random
import json
import math
import unicodedata
import requests
import ssl
import tempfile
import shutil
import copy

from datetime import timedelta
from urllib.parse import urlencode, unquote_plus, urlparse
from lxml import html
from flask import Response, abort, send_file
from io import BytesIO
from PIL import Image, UnidentifiedImageError
from requests.adapters import HTTPAdapter
from ..ssrf_guard import fetch as guarded_fetch, is_public_scope, validate, SSRFRejected

# FF
from support import SupportDiscord
from ..setup import *
from ..site_util_av import SiteUtilAv
from ..entity_base import EntityThumb, EntityExtra
from ..trans_util import TransUtil
from ..entity_base import EntityActor

_CURL_CFFI_AVAILABLE = False

try:
    from dateutil.parser import parse
except ImportError:
    os.system("pip install dateutils")
    from dateutil.parser import parse

# Selenium Imports
#try:
#    from selenium import webdriver
#    from selenium.webdriver.common.by import By
#    from selenium.webdriver.support.ui import WebDriverWait
#    from selenium.webdriver.support import expected_conditions as EC
#    from selenium.common.exceptions import TimeoutException, WebDriverException
#    is_selenium_available = True
#except ImportError:
#    is_selenium_available = False

is_selenium_available = False

# Stealth Import
#try:
#    from selenium_stealth import stealth
#    is_stealth_available = True
#except ImportError:
#    is_stealth_available = False

def fix_broken_korean_bytes(text):
    import re
    # 연속된 <0xXX> 패턴 추출
    pattern = re.compile(r'(?:<0x[0-9A-Fa-f]{2}>)+')

    def replace_match(match):
        hex_string = match.group(0)
        hex_values = re.findall(r'0x([0-9A-Fa-f]{2})', hex_string)
        byte_data = bytes([int(h, 16) for h in hex_values])
        try: 
            return byte_data.decode('utf-8')
        except UnicodeDecodeError:
            return byte_data.decode('utf-8', errors='replace')
        except Exception as e:
            from ..setup import logger
            logger.warning(f"Byte fix parsing error for chunk '{hex_string}': {e}")
            return hex_string

    try:
        fixed_text = pattern.sub(replace_match, text)
        return fixed_text
    except Exception as e_main:
        from ..setup import logger
        logger.error(f"Critical error in fix_broken_korean_bytes: {e_main}")
        return text

class _AvTask:
    """One bounded lane per process, with cooperative waits in gevent workers."""
    from threading import Lock
    _lock = Lock()
    _executors = {}
    _semaphores = {}

    def __init__(self, lane, callback):
        from flask import current_app, has_app_context
        app = current_app._get_current_object() if has_app_context() else None
        lane_key = (os.getpid(), lane)

        def execute():
            if app is not None:
                with app.app_context():
                    return callback()
            return callback()

        try:
            from gevent import monkey
            cooperative = monkey.is_module_patched('socket')
        except ImportError:
            cooperative = False
        if cooperative:
            import gevent
            from gevent.lock import Semaphore
            semaphore = self._semaphores.setdefault(lane_key, Semaphore(1))

            def run():
                with semaphore:
                    return execute()
            self._future = gevent.spawn(run)
            self._cooperative = True
            gevent.sleep(0)
        else:
            from concurrent.futures import ThreadPoolExecutor
            with self._lock:
                if lane_key not in self._executors:
                    self._executors[lane_key] = ThreadPoolExecutor(max_workers=1, thread_name_prefix='av-' + lane)
                executor = self._executors[lane_key]
            self._future = executor.submit(execute)
            self._cooperative = False

    def result(self):
        return self._future.get() if self._cooperative else self._future.result()


class SiteAvBase:
    site_name = None
    site_char = None
    module_char = None
    
    session = None
    base_default_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    default_headers = None
    config = None
    MetadataSetting = None

    @classmethod
    def get_base_default_headers(cls):
        try:
            from .. import site_util
            su_headers = getattr(site_util, 'default_headers', None)
            if su_headers and isinstance(su_headers, dict):
                return su_headers.copy()
        except Exception as e:
            logger.debug(f"[SiteAvBase] site_util default_headers 참조 예외: {e}")
        return cls.base_default_headers.copy()

    @classmethod
    def sync_site_default_headers(cls):
        """site_util의 최신 기본 헤더와 사이트별 특화 헤더(Referer, Cookie 등)를 병합하여 일원화"""
        base_headers = cls.get_base_default_headers()
        current_headers = cls.default_headers.copy() if cls.default_headers else {}

        # 사이트별 보존 대상 특화 헤더 식별
        special_keys = {
            'referer', 'cookie', 'sec-ch-ua', 'sec-ch-ua-mobile', 'sec-ch-ua-platform',
            'sec-fetch-dest', 'sec-fetch-mode', 'sec-fetch-site', 'sec-fetch-user',
            'upgrade-insecure-requests', 'dnt', 'cache-control', 'connection', 'x-requested-with'
        }

        special_headers = {}
        for k, v in current_headers.items():
            k_lower = k.lower()
            if k_lower in special_keys or (k_lower not in ('user-agent', 'accept', 'accept-language') and not k_lower.startswith('sec-')):
                special_headers[k] = v

        # 최신 브라우저 공통 헤더 위에 사이트 특화 헤더 덮어쓰기
        merged_headers = base_headers.copy()
        for k, v in special_headers.items():
            k_lower = k.lower()
            for existing_k in list(merged_headers.keys()):
                if existing_k.lower() == k_lower:
                    merged_headers.pop(existing_k, None)
            merged_headers[k] = v

        cls.default_headers = merged_headers

    _cf_cookies = {}
    _cf_cookie_timestamp = 0
    CF_COOKIE_EXPIRY = 3600

    from threading import Lock
    _ollama_lock = Lock()

    ################################################
    # region 기본적인 것들

    # 각 사이트별로 session 객체 생성
    @classmethod
    def get_session(cls):
        """
        세션을 초기화하는 메소드
        :return: requests.Session 객체
        """
        if F.config['run_celery'] == False:
            try:
                from requests_cache import CachedSession

                # 대용량 비디오 스트림 및 동영상 파일 캐싱 제외 필터
                def is_cacheable_response(response):
                    content_type = response.headers.get('Content-Type', '').lower()
                    if 'video/' in content_type:
                        return False
                    url_clean = response.request.url.lower().split('?')[0]
                    if url_clean.endswith(('.mp4', '.m4v', '.mkv', '.webm', '.m3u8', '.ts', '.ism')):
                        return False
                    if '/pv/' in url_clean or '/sample/' in url_clean or '/up/' in url_clean:
                        if any(ext in url_clean for ext in ['.mp4', '.m3u8', 'sample']):
                            return False
                    return True

                session = CachedSession(
                    os.path.join(path_data, 'db', 'av_cache'),
                    use_temp=True,
                    expire_after=timedelta(hours=6),
                    filter_fn=is_cacheable_response,
                )
                # logger.debug("requests_cache.CachedSession initialized successfully.")
            except Exception as e:
                logger.debug("requests cache 사용 안함: %s", e)
                session = requests.Session()
        else:
            # 2025.07.12
            # Celery 환경에서는 requests_cache를 사용하지 않음.
            session = requests.Session()
        return session


    @classmethod
    def get_tree(cls, url, **kwargs):
        text = cls.get_text(url, **kwargs)
        if text is None:
            return None
        try:
            return html.fromstring(text)
        except Exception as e:
            logger.error(f"페이지 응답 분석 실패: {url} — {e}")
            return None


    @classmethod
    def get_text(cls, url, **kwargs):
        res = cls.get_response_cffi(url, **kwargs)
        if res is None:
            logger.warning(f"get_text: get_response returned None for URL: {url}")
            return None
        if 200 <= res.status_code < 300:
            return res.text
        else:
            logger.warning(f"get_text: Received non-2xx status code {res.status_code} for URL: {url}")
            return None


    @classmethod
    def get_response(cls, url, **kwargs):
        try:
            from .site_dmm import SiteDmm
            from .site_mgstage import SiteMgstage
            CONTEXT_SWITCH_RULES = {
                'dmm.co.jp': SiteDmm,
                'dmm.com': SiteDmm,
                'mgstage.com': SiteMgstage,
                'r18.com': SiteMgstage,
            }
        except ImportError:
            CONTEXT_SWITCH_RULES = {}

        # 기본 프록시
        proxies = kwargs.pop("proxies", None)
        if not proxies and cls.config and cls.config.get('use_proxy', False):
            p_url = cls.config.get('proxy_url')
            if p_url: proxies = {"http": p_url, "https": p_url}

        # 기본 공통 헤더를 바탕으로 호출부 전달 헤더를 안전하게 병합
        base_req_headers = cls.default_headers.copy() if cls.default_headers else cls.get_base_default_headers()
        passed_headers = kwargs.pop("headers", None)
        request_headers = base_req_headers.copy()
        if passed_headers and isinstance(passed_headers, dict):
            request_headers.update(passed_headers)

        # 스위치 모듈 로직: 대상 CDN 도메인 감지 시 해당 사이트의 프록시/헤더로 강제 오버라이드
        for domain, expert_module in CONTEXT_SWITCH_RULES.items():
            if domain in url:
                if expert_module and cls.site_name != expert_module.site_name:
                    if expert_module.config and expert_module.config.get('use_proxy', False):
                        p_url = expert_module.config.get('proxy_url')
                        proxies = {"http": p_url, "https": p_url} if p_url else None
                    else:
                        proxies = None
                    
                    if expert_module.default_headers:
                        request_headers.update(expert_module.default_headers)

                    if expert_module.site_name == 'dmm':
                        request_headers['Referer'] = 'https://www.dmm.co.jp/'
                        request_headers['Cookie'] = 'age_check_done=1'
                    elif expert_module.site_name == 'mgstage':
                        request_headers['Referer'] = 'https://www.mgstage.com/'
                        request_headers['Cookie'] = "coc=1;mgs_agef=1;"
                break

        if 'dmm.co.jp' in url and cls.site_name == 'dmm':
            request_headers['Cookie'] = 'age_check_done=1'

        if 'fc2.com' in url or 'laxd.com' in url:
            if 'Referer' not in request_headers:
                request_headers['Referer'] = 'https://adult.contents.fc2.com/'
            if 'Cookie' not in request_headers:
                request_headers['Cookie'] = 'wei6H=1; GDPRCHECK=true'

        method = kwargs.pop("method", "GET")
        post_data = kwargs.pop("post_data", None)
        if post_data:
            method = "POST"
            kwargs["data"] = post_data

        max_attempts = kwargs.pop("max_retries", 3)
        for attempt in range(max_attempts):
            try:
                if is_public_scope():
                    if method.upper() != 'GET':
                        raise SSRFRejected()
                    from urllib.parse import urljoin, urlsplit
                    from ..ssrf_guard import destination, _redirect_cookies, MAX_IMAGE_BYTES
                    from requests.cookies import get_cookie_header
                    current, seen, origin = url, set(), None
                    crossed = False
                    for hop in range(6):
                        current, host, port, _ = destination(current)
                        if current in seen:
                            raise SSRFRejected()
                        seen.add(current)
                        next_origin = (urlsplit(current).scheme, host, port)
                        crossed = crossed or (origin is not None and origin != next_origin)
                        origin = next_origin
                        options = dict(kwargs, allow_redirects=False)
                        outgoing = dict(request_headers)
                        # Explicit per-request values suppress inherited credentials,
                        # without copying or changing the initialized site session.
                        outgoing.update({'Host': None, 'Proxy-Authorization': None})
                        if crossed:
                            outgoing.update({'Authorization': None, 'Cookie': ''})
                            options.update(auth=lambda prepared: prepared, cookies=None)
                        else:
                            cookie_headers = dict(getattr(cls.session, 'headers', {}) or {})
                            cookie_headers.update(request_headers)
                            jar = _redirect_cookies(current, cookie_headers, cls.session.cookies, kwargs.get('cookies'))
                            outgoing['Cookie'] = get_cookie_header(jar, requests.Request('GET', current).prepare()) or ''
                        res = cls.session.request(method, current, headers=outgoing, proxies=proxies, **options)
                        if res.status_code not in (301, 302, 303, 307, 308):
                            if not kwargs.get('stream', False):
                                try:
                                    if len(res.content) > MAX_IMAGE_BYTES:
                                        raise SSRFRejected()
                                finally:
                                    res.close()
                            return res
                        try:
                            location = res.headers.get('Location')
                            if (not isinstance(location, str) or not location or hop == 5 or
                                    any(ord(c) <= 32 or ord(c) == 127 for c in location) or '\\' in location):
                                raise SSRFRejected()
                            current = urljoin(current, location)
                        finally:
                            res.close()
                    raise SSRFRejected()
                res = cls.session.request(method, url, headers=request_headers, proxies=proxies, **kwargs)
                return res
            except requests.exceptions.RequestException as e:
                if attempt < max_attempts - 1:
                    logger.debug('get_response 재시도: site=%s attempt=%s/%s error=%s',
                                 cls.site_name, attempt + 1, max_attempts, e)
                    time.sleep(1.0)
                    continue
                logger.exception('get_response 실패: site=%s', cls.site_name)
                return None


    @classmethod
    def get_response_cffi(cls, url, **kwargs):
        try:
            from curl_cffi import requests as cffi_requests
            _CURL_CFFI_AVAILABLE = True
        except ImportError:
            try:
                logger.info("Installing curl_cffi...")
                import subprocess
                import sys
                subprocess.check_call([sys.executable, "-m", "pip", "install", "curl_cffi"])
                
                from curl_cffi import requests as cffi_requests
                _CURL_CFFI_AVAILABLE = True
                logger.info("curl_cffi installed successfully.")
            except Exception as e:
                logger.error(f"Failed to install curl_cffi: {e}")

        if not _CURL_CFFI_AVAILABLE:
            logger.error("curl_cffi not available.")
            return cls.get_response(url, **kwargs) # Fallback

        try:
            from .site_dmm import SiteDmm
            from .site_mgstage import SiteMgstage
            CONTEXT_SWITCH_RULES = {
                'dmm.co.jp': SiteDmm,
                'dmm.com': SiteDmm,
                'mgstage.com': SiteMgstage,
                'r18.com': SiteMgstage,
            }
        except ImportError:
            CONTEXT_SWITCH_RULES = {}

        # 기본 프록시
        proxies = kwargs.pop("proxies", None)
        if not proxies and cls.config and cls.config.get('use_proxy', False):
            p_url = cls.config.get('proxy_url')
            if p_url: proxies = {"http": p_url, "https": p_url}

        # 기본 공통 헤더를 바탕으로 호출부 전달 헤더를 안전하게 병합
        # 호출부 전달 헤더가 있으면 이를 우선 적용하고 기본 브라우저 헤더만 보충 (타 사이트 쿠키 누출 방지)
        passed_headers = kwargs.pop("headers", None)
        if passed_headers and isinstance(passed_headers, dict):
            request_headers = passed_headers.copy()
            base_headers = cls.get_base_default_headers()
            for k, v in base_headers.items():
                if k.lower() not in (h.lower() for h in request_headers.keys()):
                    request_headers[k] = v
        else:
            request_headers = cls.default_headers.copy() if cls.default_headers else cls.get_base_default_headers()

        # FlareSolverr가 뚫어놓은 쿠키가 있다면 cffi 요청에 강제 주입
        if getattr(cls, '_cf_cookies', None) and (time.time() - getattr(cls, '_cf_cookie_timestamp', 0) < getattr(cls, 'CF_COOKIE_EXPIRY', 3600)):
            current_cookies = kwargs.get('cookies', {})
            current_cookies.update(cls._cf_cookies)
            kwargs['cookies'] = current_cookies
            logger.debug(f"[{cls.site_name}] Injected CF clearance cookies into request.")

        # 스위치 모듈 로직: 대상 CDN 도메인 감지 시 해당 사이트의 프록시/헤더로 강제 오버라이드
        for domain, expert_module in CONTEXT_SWITCH_RULES.items():
            if domain in url:
                if expert_module and cls.site_name != expert_module.site_name:
                    if expert_module.config and expert_module.config.get('use_proxy', False):
                        p_url = expert_module.config.get('proxy_url')
                        proxies = {"http": p_url, "https": p_url} if p_url else None
                    else:
                        proxies = None
                    
                    if expert_module.default_headers:
                        request_headers.update(expert_module.default_headers)

                    if expert_module.site_name == 'dmm':
                        request_headers['Referer'] = 'https://www.dmm.co.jp/'
                        request_headers['Cookie'] = 'age_check_done=1'
                break

        if 'dmm.co.jp' in url and cls.site_name == 'dmm':
            request_headers['Cookie'] = 'age_check_done=1'

        if 'fc2.com' in url or 'laxd.com' in url:
            if 'Referer' not in request_headers:
                request_headers['Referer'] = 'https://adult.contents.fc2.com/'
            if 'Cookie' not in request_headers:
                request_headers['Cookie'] = 'wei6H=1; GDPRCHECK=true'

        method = kwargs.pop("method", "GET").upper()
        if "post_data" in kwargs:
            kwargs["data"] = kwargs.pop("post_data")
            if method == "GET": method = "POST"

        impersonate = kwargs.pop("impersonate", "chrome110")
        timeout = kwargs.pop("timeout", 30)
        if 'verify' in kwargs: kwargs.pop('verify') # cffi 호환

        try:
            res = cffi_requests.request(
                method=method,
                url=url,
                headers=request_headers,
                proxies=proxies,
                impersonate=impersonate,
                timeout=timeout,
                **kwargs
            )
            return res
        except Exception as e:
            logger.exception('get_response_cffi 실패: site=%s', cls.site_name)
            return None



    # 외부에서 이미지를 요청하는 URL을 만든다.
    # proxy를 사용하지 않고 가공이 필요없다면 그냥 오리지널을 리턴해야하며, 그 판단은 개별 사이트에서 한다.
    @classmethod
    def make_image_url(cls, url, mode=None):
        """
        이미지 URL을 생성하는 메소드
        :param url: 이미지 URL
        :param mode: 이미지 모드 (예: "ff_proxy")
        :return: 처리된 이미지 URL
        """
        param = {
            "site": cls.site_name,
            "url": url
        }
        if mode:
            param["mode"] = mode

        if cls.module_char != 'E':
            url = f"{F.SystemModelSetting.get('ddns')}/metadata/normal/jav_image?{urlencode(param)}"
        else:
            url = f"{F.SystemModelSetting.get('ddns')}/metadata/normal/jav_image_un?{urlencode(param)}"
        return url

    # 예고편 url
    @classmethod
    def make_video_url(cls, url):
        # Collectors preserve sources; web/file output copies apply URL proxies.
        return url

    @classmethod
    def queue_translation(cls, entity, field, text, amateur=False):
        """Keep raw values usable until the serial translation lane is joined."""
        setattr(entity, field, text)
        plan = getattr(entity, '_av_translation_plan', None)
        if plan is None:
            plan = {}
            entity._av_translation_plan = plan
        plan[field] = (text, amateur)

    @classmethod
    def start_translation_work(cls, entity):
        if getattr(entity, '_av_translation_job', None) is not None:
            return
        plan = getattr(entity, '_av_translation_plan', None)
        if not plan:
            return
        from types import SimpleNamespace
        # Amateur title matching only needs names, not the mutable actor objects.
        actor_context = SimpleNamespace(actor=[{
            key: (actor.get(key) if isinstance(actor, dict) else getattr(actor, key, '')) or ''
            for key in ('name_org', 'name_ko')
        } for actor in (entity.actor or [])])
        tasks = sorted(plan.items(), key=lambda item: (item[0] == 'plot', item[0]))
        entity._av_translation_plan = {}
        # The model provenance and settings belong to this item, not the site class.
        translator = type(cls.__name__ + 'Translation', (cls,), {
            'config': copy.deepcopy(cls.config), '_last_used_llm_model': None})

        def translate():
            values = {}
            for field, (raw, amateur) in tasks:
                try:
                    value = (translator.trans_amateur_title(raw, entity=actor_context) if amateur
                             else translator.trans_by_llm(raw))
                    values[field] = (raw, value if value is not None else raw)
                except Exception:
                    logger.exception('[%s] %s 번역 실패, 원문 유지', cls.site_name, field)
                    values[field] = (raw, raw)
            return values, translator._last_used_llm_model
        entity._av_translation_job = _AvTask('translation', translate)

    @classmethod
    def finish_translation_work(cls, entity):
        cls.start_translation_work(entity)
        while getattr(entity, '_av_translation_job', None) is not None:
            job = entity._av_translation_job
            try:
                values, model = job.result()
                for field, (raw, translated) in values.items():
                    if getattr(entity, field, None) == raw:
                        setattr(entity, field, translated)
                if model:
                    entity.extra_info['ai_translator'] = f'Ollama ({model})'
            except Exception:
                logger.exception('[%s] 번역 작업 실패, 원문 유지', cls.site_name)
            finally:
                entity._av_translation_job = None
            cls.start_translation_work(entity)
        entity.extra_info.setdefault('ai_translator', 'Default (FF)')

        excess_newlines = re.compile(r'\r?\n(?:[^\S\r\n]*\r?\n){2,}')
        plot = getattr(entity, 'plot', None)
        if isinstance(plot, str):
            entity.plot = excess_newlines.sub('\n\n', plot)
        original = getattr(entity, 'original', None)
        if isinstance(original, dict) and isinstance(original.get('plot'), str):
            original['plot'] = excess_newlines.sub('\n\n', original['plot'])

    @classmethod
    def trans(cls, text, source="ja", target="ko"):
        text = text.strip()
        if not text:
            return text
        if cls.config and cls.config.get('trans_option') == 'not_using':
            return text

        if getattr(cls, 'site_name', '') == 'tpdb' or getattr(cls, 'module_char', '') == 'W':
            source = "en"

        if cls.config and cls.config.get('trans_option') == 'using':
            return TransUtil.trans(text, source=source, target=target).strip()
        elif cls.config and cls.config.get('trans_option') == 'using_plugin':
            try:
                from trans import SupportTrans
                return SupportTrans.translate(text, source=source, target=target).strip()
            except Exception as e:
                logger.error(f"trans plugin error: {str(e)}")
                return TransUtil.trans_web2(text, source=source, target=target).strip()
        else:
            return TransUtil.trans(text, source=source, target=target).strip()

    @classmethod
    def trans_by_llm(cls, text):
        """Ollama AI를 이용한 번역 엔진. 에러 시 기본 trans()로 자동 폴백"""
        text = text.strip()
        if not text: return text
        
        # 구글/기본 번역기 폴백용 문맥 보존형 스마트 쪼개기 헬퍼
        def safe_fallback_trans(target_text, chunk_limit=1200):
            if len(target_text) <= chunk_limit:
                return cls.trans(target_text)
            
            logger.debug(f"[{cls.site_name}] 기본 번역기 단일 허용량 초과 ({len(target_text)}자) ➔ 문단 단위 스마트 쪼개기 진행...")
            
            paragraphs = target_text.split('\n')
            chunks = []
            current_chunk = ""
            
            for p in paragraphs:
                if len(p) > chunk_limit:
                    if current_chunk:
                        chunks.append(current_chunk)
                        current_chunk = ""
                    for i in range(0, len(p), chunk_limit):
                        chunks.append(p[i:i+chunk_limit])
                    continue
                
                if len(current_chunk) + len(p) + 1 > chunk_limit:
                    chunks.append(current_chunk)
                    current_chunk = p
                else:
                    current_chunk = (current_chunk + "\n" + p) if current_chunk else p
                        
            if current_chunk:
                chunks.append(current_chunk)
                
            translated_chunks = [cls.trans(chunk) for chunk in chunks]
            return "\n".join(translated_chunks)
        
        if not cls.config:
            logger.warning(f"[{cls.site_name}] cls.config가 없어 기본 번역기로 폴백합니다.")
            return safe_fallback_trans(text)

        if not cls.config.get('use_ollama'):
            return safe_fallback_trans(text)

        # 설정된 num_ctx(기본 2048, 최대 8192 등)를 기반으로 동적 입력 허용치 산출
        num_ctx_val = int(cls.config.get('ollama_num_ctx') or 2048)

        # 시스템 프롬프트 및 응답 출력 토큰 버퍼를 감안하여 입력 안전 문자 수 동적 계산
        # 다국어(한/일/영) 1글자당 약 1.5~2.5토큰 소모 기준
        safe_input_char_limit = max(800, int((num_ctx_val - 600) * 0.7))

        # 텍스트가 num_ctx 안전 범위를 초과하는 경우에만 num_ctx 비례 단위로 동적 분할 번역
        if len(text) > safe_input_char_limit:
            logger.debug(f"[{cls.site_name}] 본문 길이({len(text)}자)가 num_ctx({num_ctx_val}) 안전 범위({safe_input_char_limit}자)를 초과하여 동적 분할 번역을 수행합니다.")
            paragraphs = text.split('\n')
            llm_chunks = []
            cur_llm_chunk = ""

            for p in paragraphs:
                if len(p) > safe_input_char_limit:
                    if cur_llm_chunk:
                        llm_chunks.append(cur_llm_chunk)
                        cur_llm_chunk = ""
                    for i in range(0, len(p), safe_input_char_limit):
                        llm_chunks.append(p[i:i+safe_input_char_limit])
                    continue

                if len(cur_llm_chunk) + len(p) + 1 > safe_input_char_limit:
                    llm_chunks.append(cur_llm_chunk)
                    cur_llm_chunk = p
                else:
                    cur_llm_chunk = (cur_llm_chunk + "\n" + p) if cur_llm_chunk else p

            if cur_llm_chunk:
                llm_chunks.append(cur_llm_chunk)

            translated_parts = []
            for c_idx, chunk_text in enumerate(llm_chunks):
                t_res = cls._call_single_ollama(chunk_text, num_ctx_val)
                if not t_res:
                    return safe_fallback_trans(text)
                translated_parts.append(t_res)

            return "\n".join(translated_parts)

        # 안전 범위 이내인 일반 문장은 단일 요청으로 원문 전체를 한 번에 번역
        res_single = cls._call_single_ollama(text, num_ctx_val)
        if not res_single:
            return safe_fallback_trans(text)
        return res_single

    @staticmethod
    def _ollama_model_load_status(api_url, model):
        if not isinstance(api_url, str) or not isinstance(model, str) or not model.strip():
            return 'UNKNOWN'

        try:
            chat_url = urlparse(api_url)
            host = chat_url.hostname
            _ = chat_url.port  # Malformed ports raise ValueError.
            path = chat_url.path.removesuffix('/')
            if (chat_url.scheme not in ('http', 'https') or not host or any(char.isspace() for char in host)
                    or not path.endswith('/api/chat')):
                return 'UNKNOWN'

            ps_url = chat_url._replace(path=path.removesuffix('chat') + 'ps', fragment='').geturl()
            response = requests.get(ps_url, timeout=3, allow_redirects=False)
            if response.status_code != 200:
                return 'UNKNOWN'
            data = response.json()
        except (ValueError, requests.exceptions.RequestException):
            return 'UNKNOWN'

        models = data.get('models') if isinstance(data, dict) else None
        if not isinstance(models, list):
            return 'UNKNOWN'

        def tagged(name):
            return name if ':' in name.rsplit('/', 1)[-1] else f'{name}:latest'

        requested = tagged(model)
        loaded = False
        for entry in models:
            if not isinstance(entry, dict):
                return 'UNKNOWN'
            names = [name for name in (entry.get('model'), entry.get('name')) if isinstance(name, str) and name.strip()]
            if not names:
                return 'UNKNOWN'
            if any(tagged(name) == requested for name in names):
                loaded = True
        return 'LOADED' if loaded else 'NOT_LOADED'

    @classmethod
    def _call_single_ollama(cls, text, num_ctx_val):
        """Ollama API 단일 호출 및 결과 정제 내부 헬퍼"""
        payload = {
            "model": cls.config.get('ollama_model', 'gemma2:27b'),
            "messages": [
                {
                    "role": "user",
                    "content": f"{cls.config.get('ollama_system_prompt') or ''}\n\n[번역할 원문]\n{text}",
                },
            ],
            "stream": False,
            "think": bool(cls.MetadataSetting.get_bool('jav_censored_ollama_think')),
            "options": {
                "temperature": cls.config.get('ollama_temp', 0.2),
                "top_p": cls.config.get('ollama_top_p', 0.95),
                "top_k": cls.config.get('ollama_top_k', 40),
                "repeat_penalty": cls.config.get('ollama_repeat_penalty', 1.15),
                "num_ctx": num_ctx_val,
            }
        }

        api_url = cls.config.get('ollama_url', 'http://ollama:11434/api/chat')
        # Thinking OFF 장문 실측 기준 0.06초/자에 25% 여유를 반영한다.
        timeout = max(120, (len(text) * 3 + 39) // 40)

        try:
            target_preview = text.replace('\n', ' ')[:35]
            with cls._ollama_lock:
                load_status = cls._ollama_model_load_status(api_url, payload['model'])
                if load_status == 'NOT_LOADED':
                    timeout += 200
                logger.debug("[%s] [Ollama] 요청 전송 (길이: %s자, num_ctx: %s, 로딩 상태: %s, 타임아웃: %s초) ➔ 원문: '%s...'",
                             cls.site_name, len(text), num_ctx_val, load_status, timeout, target_preview)
                response = requests.post(api_url, json=payload, timeout=timeout)
                if response.status_code != 200:
                    logger.error(f"[{cls.site_name}] [Ollama] HTTP Error: {response.status_code}. Response: {response.text[:200]}")
                    response.raise_for_status()
                    
                result_json = response.json()

            raw_output = result_json.get("message", {}).get("content", "").strip()
            eval_count = result_json.get("eval_count", 0)
            prompt_eval_count = result_json.get("prompt_eval_count", 0)
            done_reason = result_json.get("done_reason", "unknown")
            
            if not raw_output:
                logger.warning(f"[{cls.site_name}] [Ollama] AI 응답이 비어있습니다. (입력토큰: {prompt_eval_count}, 출력토큰: {eval_count}, 사유: '{done_reason}')")
                return None

            fixed_output = fix_broken_korean_bytes(raw_output)
            
            replacements = {
                r'$\rightarrow$': '→', r'$\leftarrow$': '←', r'$\leftrightarrow$': '↔',
                r'$\Rightarrow$': '⇒', r'$\Leftarrow$': '⇐', r'$\Leftrightarrow$': '⇔',
                r'$\uparrow$': '↑', r'$\downarrow$': '↓',
                r'\rightarrow': '→', r'\leftarrow': '←', r'\leftrightarrow': '↔',
                r'\Rightarrow': '⇒', r'\Leftarrow': '⇐', r'\Leftrightarrow': '⇔',
                r'\uparrow': '↑', r'\downarrow': '↓',
                r'\leq': '≤', r'\geq': '≥', r'\neq': '≠', r'\approx': '≈',
                r'\times': '×', r'\div': '÷', r'\pm': '±', r'\cdot': '·', r'\infty': '∞',
                r'\*': '*', r'\#': '#', r'\_': '_', r'\[': '[', r'\]': ']',
                r'\(': '(', r'\)': ')', r'\{': '{', r'\}': '}', r'\|': '|',
                r'\&': '&', r'\$': '$', r'\%': '%',
            }
            
            for bad_str, good_str in replacements.items():
                if bad_str in fixed_output:
                    fixed_output = fixed_output.replace(bad_str, good_str)

            if not fixed_output.strip():
                return None

            cls._last_used_llm_model = payload["model"]
            result_preview = fixed_output.replace('\n', ' ')[:45]
            logger.debug(f"[{cls.site_name}] [Ollama] 번역 완료 (출력: {eval_count}토큰) ➔ 결과: '{result_preview}...'")
            return fixed_output

        except requests.exceptions.Timeout:
            logger.error(f"[{cls.site_name}] [Ollama] 타임아웃 발생 ({timeout}초)")
            return None
        except requests.exceptions.ConnectionError:
            logger.error(f"[{cls.site_name}] [Ollama] 서버 연결 실패 ({api_url})")
            return None
        except Exception as e:
            logger.error(f"[{cls.site_name}] [Ollama] 예외 발생: {e}")
            logger.error(traceback.format_exc())
            return None


    @classmethod
    def _kana_to_hangul(cls, text):
        """외래어 표기법 및 통용 발음 기준의 완전 독립형 일본어 가나-한글 음차 변환기"""
        if not text:
            return ""

        # 가타카나를 히라가나로 정규화
        normalized = ""
        for ch in text:
            code = ord(ch)
            if 0x30A1 <= code <= 0x30F6:
                normalized += chr(code - 0x60)
            else:
                normalized += ch

        digraphs = {
            'きゃ': '캬', 'きゅ': '큐', 'きょ': '쿄',
            'しゃ': '샤', 'しゅ': '슈', 'しょ': '쇼',
            'ちゃ': '차', 'ちゅ': '추', 'ちょ': '초',
            'にゃ': '냐', 'にゅ': '뉴', 'にょ': '뇨',
            'ひゃ': '햐', 'ひゅ': '휴', 'ひょ': '효',
            'みゃ': '먀', 'みゅ': '뮤', 'みょ': '묘',
            'りゃ': '랴', 'りゅ': '류', 'りょ': '료',
            'ぎゃ': '갸', 'ぎゅ': '규', 'ぎょ': '교',
            'じゃ': '자', 'じゅ': '주', 'じょ': '조',
            'ぢゃ': '자', 'ぢゅ': '주', 'ぢょ': '조',
            'びゃ': '뱌', 'びゅ': '뷰', 'びょ': '뵤',
            'ぴゃ': '퍄', 'ぴゅ': '퓨', 'ぴょ': '표',
            'てぃ': '티', 'でぃ': '디',
            'ふぁ': '파', 'ふぃ': '피', 'ふぇ': '페', 'ふぉ': '포',
            'ゔぁ': '바', 'ゔぃ': '비', 'ゔ': '부', 'ゔぇ': '베', 'ゔぉ': '보'
        }

        monographs = {
            'あ': '아', 'い': '이', 'う': '우', 'え': '에', 'お': '오',
            'か': '카', 'き': '키', 'く': '쿠', 'け': '케', 'こ': '코',
            'さ': '사', 'し': '시', 'す': '스', 'せ': '세', 'そ': '소',
            'た': '타', 'ち': '치', 'つ': '츠', 'て': '테', 'と': '토',
            'な': '나', 'に': '니', 'ぬ': '누', 'ね': '네', 'の': '노',
            'は': '하', 'ひ': '히', 'ふ': '후', 'へ': '헤', 'ほ': '호',
            'ま': '마', 'み': '미', 'む': '무', 'め': '메', 'も': '모',
            'や': '야', 'ゆ': '유', 'よ': '요',
            'ら': '라', 'り': '리', 'る': '루', 'れ': '레', 'ろ': '로',
            'わ': '와', 'ゐ': '이', 'ゑ': '에', 'を': '오',
            'が': '가', 'ぎ': '기', 'ぐ': '구', 'げ': '게', 'ご': '고',
            'ざ': '자', 'じ': '지', 'ず': '즈', 'ぜ': '제', 'ぞ': '조',
            'だ': '다', 'ぢ': '지', 'づ': '즈', 'で': '데', 'ど': '도',
            'ば': '바', 'び': '비', 'ぶ': '부', 'べ': '베', 'ぼ': '보',
            'ぱ': '파', 'ぴ': '피', 'ぷ': '푸', 'ぺ': '페', 'ぽ': '포',
            'ー': ''
        }

        result = []
        i = 0
        n = len(normalized)

        while i < n:
            # 복합 요음(2글자) 우선 매칭
            if i + 1 < n and normalized[i:i+2] in digraphs:
                result.append(digraphs[normalized[i:i+2]])
                i += 2
                continue

            char = normalized[i]

            # 받침 발음(ん) 처리: 직전 음절에 받침 'ㄴ' 결합
            if char == 'ん':
                if result and ('가' <= result[-1] <= '힣'):
                    prev = result[-1]
                    code = ord(prev) - 0xAC00
                    if code % 28 == 0:
                        result[-1] = chr(ord(prev) + 4)
                    else:
                        result.append('은')
                else:
                    result.append('은')
                i += 1
                continue

            # 촉음(っ) 처리: 직전 음절에 받침 'ㅅ' 결합
            if char == 'っ':
                if result and ('가' <= result[-1] <= '힣'):
                    prev = result[-1]
                    code = ord(prev) - 0xAC00
                    if code % 28 == 0:
                        result[-1] = chr(ord(prev) + 19)
                    else:
                        result.append('읏')
                else:
                    result.append('읏')
                i += 1
                continue

            if char in monographs:
                result.append(monographs[char])
            else:
                result.append(char)
            i += 1

        return "".join(result)


    @classmethod
    def trans_amateur_title(cls, text, entity=None):
        """아마추어 단문 제목 특화 하이브리드 음차/번역 엔진"""
        raw_text = str(text or '').strip()
        if not raw_text:
            return raw_text

        # 나이/연령 접미사 패턴 분리 (예: 'もも 20歳', 'さくら(21)')
        name_part = raw_text
        suffix = ""
        age_match = re.search(r'[\s(（【]?(\d{1,2})歳?[)）】]?$', raw_text)
        if age_match:
            candidate_name = raw_text[:age_match.start()].strip()
            if candidate_name:
                name_part = candidate_name
                suffix = f" {age_match.group(1)}세"

        clean_name = name_part.strip()

        # 메타데이터에 등록된 배우명과 일치하는지 확인
        if entity and getattr(entity, 'actor', None):
            for act in entity.actor:
                act_org = getattr(act, 'name_org', '') or (act.get('name_org', '') if isinstance(act, dict) else '')
                act_ko = getattr(act, 'name_ko', '') or (act.get('name_ko', '') if isinstance(act, dict) else '')
                if act_org and clean_name.lower() == act_org.lower() and act_ko:
                    logger.debug(f"[{cls.site_name}] 아마추어 제목 배우명 일치 채택: '{raw_text}' -> '{act_ko}{suffix}'")
                    return f"{act_ko}{suffix}"

        # 5자 이하의 순수 히라가나/가타카나 이름인 경우 내장 규칙 기반 음차 즉시 변환
        is_pure_kana = bool(re.match(r'^[ぁ-んァ-ヶー]+$', clean_name))
        if is_pure_kana and len(clean_name) <= 5:
            hangul_name = cls._kana_to_hangul(clean_name)
            if hangul_name:
                logger.debug(f"[{cls.site_name}] 순수 가나 규칙 기반 음차 적용: '{clean_name}' -> '{hangul_name}'")
                return f"{hangul_name}{suffix}"

        # 4자 이하의 한자 포함 단문 인명 추정 단어 처리
        if len(clean_name) <= 4 and not re.search(r'[\s,._/!?~]', clean_name):
            use_ollama = bool(cls.config and cls.config.get('use_ollama'))

            # LLM 사용 시: 설명이나 괄호 부기를 원천 차단하는 엄격한 인명 발음 전용 프롬프트 적용
            if use_ollama:
                api_url = cls.config.get('ollama_url', 'http://ollama:11434/api/chat')
                strict_name_prompt = (
                    "너는 일본어 여성 인명/예명 번역 전문 어시스턴트이다.\n"
                    "주어지는 텍스트는 성인 영상에 출연한 여성의 이름(예명)이다.\n"
                    "규칙:\n"
                    "- 사물, 식물, 과일 등의 사전적 단어 뜻으로 번역하지 말고, 반드시 한국에서 통용되는 일본 인명 발음(음차)으로만 표기할 것.\n"
                    "- 괄호, 한자 표기, 뜻풀이, 부가 설명 등 어떠한 추가 텍스트도 일절 붙이지 말 것. (예: '모모(복숭아)', '사쿠라 (벚꽃)', '아오이: 해바라기' 등 절대 금지)\n"
                    "- 인사말, 마크다운 따옴표, 줄바꿈 없이 오직 한글 이름 단어 하나만 단독으로 출력할 것.\n"
                    "예시:\n"
                    "もも -> 모모\n"
                    "さくら -> 사쿠라\n"
                    "葵 -> 아오이\n"
                    "結衣 -> 유이\n"
                    "凛 -> 린\n"
                    "美咲 -> 미사키\n"
                    "楓 -> 카에데"
                )

                payload = {
                    "model": cls.config.get('ollama_model', 'gemma4:12b'),
                    "messages": [
                        {
                            "role": "user",
                            "content": f"{strict_name_prompt}\n\n[번역할 원문]\n{clean_name}",
                        },
                    ],
                    "stream": False,
                    "think": bool(cls.MetadataSetting.get_bool('jav_censored_ollama_think')),
                    "options": {
                        "temperature": 0.1,
                        "top_p": 0.9,
                        "repeat_penalty": 1.15,
                        "num_ctx": 1024,
                    }
                }

                try:
                    with cls._ollama_lock:
                        res = requests.post(api_url, json=payload, timeout=30)
                        if res.status_code == 200:
                            raw_out = res.json().get("message", {}).get("content", "").strip()
                            # 괄호 및 부가 설명 문자열 정제
                            cleaned = re.sub(r'[\(\[\{（【].*?[\)\]\}）】]', '', raw_out).strip()
                            cleaned = re.sub(r'^[^\w가-힣]+|[^\w가-힣]+$', '', cleaned)
                            if ':' in cleaned:
                                cleaned = cleaned.split(':')[-1].strip()
                            if '->' in cleaned:
                                cleaned = cleaned.split('->')[-1].strip()

                            if cleaned and SiteUtilAv.is_include_hangul(cleaned) and len(cleaned) <= 10:
                                cls._last_used_llm_model = payload["model"]
                                logger.debug(f"[{cls.site_name}] LLM 인명 전용 음차 번역 성공: '{clean_name}' -> '{cleaned}'")
                                return f"{cleaned}{suffix}"
                except Exception as e_llm_name:
                    logger.debug(f"[{cls.site_name}] LLM 인명 전용 번역 실패, 폴백 진행: {e_llm_name}")

            # LLM 미사용 시: 인물 DB에서 한글 표기명을 우선 검색
            else:
                try:
                    from ..setup import F
                    meta_plugin = F.PluginManager.get_plugin_instance('metadata')
                    if meta_plugin:
                        meta_db_mod = meta_plugin.get_module('meta_db')
                        if meta_db_mod:
                            p_list = meta_db_mod.person_search(clean_name, domain="JAV")
                            for p in p_list:
                                if (p.get('name_org') == clean_name or p.get('name_en') == clean_name) and p.get('name_ko'):
                                    logger.debug(f"[{cls.site_name}] 인물 DB 대조 인명 채택: '{clean_name}' -> '{p['name_ko']}'")
                                    return f"{p['name_ko']}{suffix}"
                except Exception as e_db_name:
                    logger.debug(f"[{cls.site_name}] 인물 DB 대조 건너뜀: {e_db_name}")

            # 단문 인명 번역 최종 폴백
            fallback_res = cls.trans(clean_name)
            return f"{fallback_res}{suffix}"

        # 그 외 일반 서술형/문장형 제목은 표준 파이프라인 수행
        return cls.trans_by_llm(raw_text)


    # endregion 
    ################################################


    ################################################
    # region SiteAvBase 인터페이스

    # 메타데이터 라우팅 함수에서 호출한다.
    # 리턴타입: redirect 
    @classmethod
    def _local_image_path(cls, url):
        """None means remote; a matched but invalid local URL must never be fetched."""
        from urllib.parse import urlsplit, unquote
        config = cls.config or {}
        server = config.get('image_server_url') or ''
        if not isinstance(url, str) or not isinstance(server, str) or not server:
            return None
        base, target = urlsplit(server), urlsplit(url)
        if (base.scheme not in ('http', 'https') or not base.hostname or
                target.scheme != base.scheme or target.hostname != base.hostname):
            return None
        default_port = 443 if base.scheme == 'https' else 80
        if (target.port if target.port is not None else default_port) != (
                base.port if base.port is not None else default_port):
            return None
        base_path = unquote(base.path, errors='strict').rstrip('/')
        target_path = unquote(target.path, errors='strict')
        boundary_path = target_path.replace('\\', '/')
        if boundary_path != base_path and not boundary_path.startswith(base_path + '/'):
            return None
        if (any(ord(c) < 32 or ord(c) == 127 for c in url) or
                '\\' in target_path or '\x00' in target_path or
                '\\' in base_path or '..' in base_path.split('/')):
            raise ValueError('Invalid local image URL')
        relative = target_path[len(base_path):]
        if relative.startswith('/'):
            relative = relative[1:]
        if relative.startswith('/') or '..' in relative.split('/'):
            raise ValueError('Invalid local image path')
        root = config.get('image_server_local_path')
        if not isinstance(root, str) or not root.strip() or '\x00' in root:
            raise ValueError('Invalid local image root')
        root = os.path.abspath(root)
        candidate = os.path.abspath(os.path.join(root, relative))
        # Deliberately lexical: administrator-managed symlinks remain supported.
        if root == os.path.sep or os.path.commonpath([root, candidate]) != root:
            raise ValueError('Invalid local image path')
        return candidate

    @classmethod
    def jav_image(cls, url=None, mode=None, site=None):
        from ..ssrf_guard import unwrap_image_url
        # 중첩 프록시 URL 인입 시 순수 원본 이미지 주소 언래핑
        for _ in range(4):
            if not (url and '/metadata/normal/jav_image' in url and 'url=' in url):
                break
            try:
                from urllib.parse import parse_qs, urlparse
                parsed_nested = urlparse(url)
                qs = parse_qs(parsed_nested.query)
                if 'url' in qs and qs['url']:
                    nested = qs['url'][0]
                    if nested == url:
                        break
                    url = nested
                if not site and 'site' in qs and qs['site']:
                    site = qs['site'][0]
            except Exception as e_unwrap:
                logger.debug(f"[SiteAvBase] 중첩 프록시 URL 언래핑 예외: {e_unwrap}")
                break

        url = unwrap_image_url(url)

        # 공개 요청은 URL만 받는다. 두 URL을 받는 기존 합성 모드는 아래에서 검증한다.
        if is_public_scope() and mode != 'merge_covers':
            if not isinstance(url, str) or not url.startswith(('http://', 'https://')):
                abort(400)

        # 내 이미지 서버 URL인 경우 HTTP 요청 대신 로컬 디스크에서 직접 검증 및 서빙
        try:
            disk_path = cls._local_image_path(url)
        except (ValueError, TypeError):
            abort(403)

        if disk_path is not None:

            # 비동기 파일 저장 타이밍 이슈 방어: 파일이 생성되고 크기가 유효해질 때까지 대기 확인 (최대 1.6초)
            for _ in range(8):
                if os.path.isfile(disk_path) and os.path.getsize(disk_path) > 0:
                    break
                time.sleep(0.2)

            if os.path.isfile(disk_path) and os.path.getsize(disk_path) > 0:
                if not mode:
                    try:
                        with Image.open(disk_path) as image:
                            image.load()
                            if image.format not in ('JPEG', 'PNG', 'WEBP', 'GIF'):
                                abort(415)
                            mime = Image.MIME.get(image.format)
                            if not mime: abort(415)
                        return send_file(disk_path, mimetype=mime)
                    except (UnidentifiedImageError, OSError):
                        abort(415)
                # 크롭 모드가 지정되어 있으면 로컬 파일 이미지를 직접 열어 처리
                im = cls.imopen(disk_path)
                if im is not None:
                    return cls.default_jav_image(disk_path, mode=mode)

        # 원격 외부 URL에 대한 기본 처리
        return cls.default_jav_image(url, mode)


    @classmethod
    def jav_video(cls, url):
        def stream_failure(status, reason):
            return Response('', status=status, headers={'X-Metadata-Trailer-Error': reason})
        try:
            from flask import request
            try:
                from .site_dmm import SiteDmm
                from .site_mgstage import SiteMgstage
                CONTEXT_SWITCH_RULES = {
                    'dmm.co.jp': SiteDmm,
                    'dmm.com': SiteDmm,
                    'mgstage.com': SiteMgstage,
                    'r18.com': SiteMgstage,
                }
            except ImportError:
                CONTEXT_SWITCH_RULES = {}

            proxies = None
            if cls.config and cls.config.get('use_proxy', False):
                proxies = {"http": cls.config['proxy_url'], "https": cls.config['proxy_url']}

            request_headers = cls.default_headers.copy() if cls.default_headers else cls.base_default_headers.copy()

            for domain, expert_module in CONTEXT_SWITCH_RULES.items():
                if domain in url:
                    if expert_module and cls.site_name != expert_module.site_name:
                        logger.debug(f"jav_video: Overriding proxy/headers for '{cls.site_name}' with settings from '{expert_module.site_name}' for URL: [remote media]")

                        if expert_module.config and expert_module.config.get('use_proxy', False):
                            proxies = {"http": expert_module.config['proxy_url'], "https": expert_module.config['proxy_url']}
                        else:
                            proxies = None

                        request_headers.update(expert_module.default_headers)
                        if expert_module.site_name == 'dmm':
                            request_headers['Referer'] = 'https://www.dmm.co.jp/'
                            request_headers['Cookie'] = 'age_check_done=1'
                        elif expert_module.site_name == 'mgstage':
                            request_headers['Referer'] = 'https://www.mgstage.com/'
                            request_headers['Cookie'] = "coc=1;mgs_agef=1;"
                    break

            # FC2 및 LAXD Video CDN 헤더 보정
            if 'fc2.com' in url or 'laxd.com' in url:
                request_headers['Referer'] = 'https://adult.contents.fc2.com/'
                request_headers['Cookie'] = 'wei6H=1; GDPRCHECK=true'

            # 클라이언트(Plex/브라우저/다운로더)의 부분 재생 Range 헤더 포워딩
            client_range = request.headers.get('Range')
            if client_range:
                request_headers['Range'] = client_range

            # 캐시 DB 개입을 원천 차단하기 위해 순수 독립 requests 세션 사용
            stream_session = requests.Session()

            req = None
            first_chunk = None
            chunk_iter = None
            max_attempts = 3
            retry_delay = 2

            for attempt in range(max_attempts):
                try:
                    if is_public_scope():
                        req = guarded_fetch(url, proxy=proxies, transport=stream_session,
                                            headers=request_headers, stream=True,
                                            timeout=(10, 30), verify=False)
                    else:
                        req = stream_session.get(url, proxies=proxies,
                                                 headers=request_headers, stream=True,
                                                 timeout=(10, 30), verify=False)

                    if req.status_code in [200, 206]:
                        content_type = req.headers.get('Content-Type', '').lower()
                        is_html_type = 'text/html' in content_type or 'text/plain' in content_type

                        # 응답 본문 첫 청크 검사 (HTML 에러 페이지 여부 확인)
                        chunk_iter = req.iter_content(chunk_size=65536)
                        first_chunk = next(chunk_iter, None)

                        is_error_page = False
                        if is_html_type:
                            is_error_page = True
                        elif first_chunk:
                            first_chunk_trimmed = first_chunk.lstrip()[:200].lower()
                            first_chunk_sample = first_chunk[:2048].lower()
                            if (first_chunk_trimmed.startswith((b'<!doctype', b'<html', b'<?xml')) or
                                b'laxd video' in first_chunk_sample or
                                '動画へアクセスできません'.encode('utf-8') in first_chunk_sample):
                                is_error_page = True

                        if is_error_page or not first_chunk:
                            req.close()
                            first_chunk = None
                            chunk_iter = None
                            if attempt < max_attempts - 1:
                                logger.warning(f"jav_video: 동영상이 아닌 HTML/에러 페이지 응답 감지 ({attempt + 1}/{max_attempts}회): [remote media]. {retry_delay}초 후 재시도...")
                                time.sleep(retry_delay)
                                continue
                            else:
                                logger.error(f"jav_video: 동영상 스트림 접근 불가 (에러 페이지 응답, {max_attempts}회 시도 초과): [remote media]")
                                stream_session.close()
                                return stream_failure(404, 'invalid_content')

                        # 정상 동영상 스트림 확인 완료
                        break
                    elif attempt < max_attempts - 1:
                        req.close()
                        logger.warning(f"jav_video: HTTP {req.status_code} 실패 ({attempt + 1}/{max_attempts}회): [remote media]. 2초 후 재시도...")
                        time.sleep(2)
                    else:
                        logger.error(f"jav_video: 스트림 연결 실패 (HTTP {req.status_code}, {max_attempts}회 시도 초과): [remote media]")
                        req.close()
                        stream_session.close()
                        return stream_failure(req.status_code if req.status_code >= 400 else 502,
                                              'not_found' if req.status_code in (404, 410) else 'upstream_error')
                except requests.exceptions.RequestException as e_req:
                    if req is not None:
                        req.close()
                    if attempt < max_attempts - 1:
                        logger.debug('jav_video: 연결 오류 (%s/%s회), 2초 후 재시도: %s', attempt + 1, max_attempts, e_req)
                        time.sleep(2)
                    else:
                        logger.exception('jav_video: 연결 실패 (%s회 시도 초과)', max_attempts)
                        stream_session.close()
                        if isinstance(e_req, requests.exceptions.SSLError):
                            return stream_failure(502, 'tls_error')
                        return stream_failure(504 if isinstance(e_req, requests.exceptions.Timeout) else 502, 'connection_error')

        except SSRFRejected:
            if 'stream_session' in locals():
                stream_session.close()
            raise
        except Exception as e:
            if 'stream_session' in locals():
                stream_session.close()
            logger.exception('jav_video: 처리 예외')
            return stream_failure(500, 'proxy_error')

        # 전체 스트리밍/다운로드 누적 전송 최대 허용 시간 (3분 = 180초)
        max_stream_duration = 180

        def generate_content():
            stream_start_time = time.time()
            try:
                if first_chunk:
                    yield first_chunk
                if chunk_iter:
                    for chunk in chunk_iter:
                        # 누적 전송 시간이 제한을 초과하면 연결 강제 종료
                        if time.time() - stream_start_time > max_stream_duration:
                            logger.warning(f"jav_video: 전체 전송 허용 시간({max_stream_duration}초) 초과로 스트림 중단: [remote media]")
                            break
                        if chunk:
                            yield chunk
            except Exception as e_stream:
                logger.debug('jav_video: 전송 중단: %s', e_stream, exc_info=True)
            finally:
                if req:
                    req.close()
                stream_session.close()

        detected_content_type = req.headers.get('Content-Type', '')
        if not detected_content_type or not detected_content_type.lower().startswith('video/'):
            detected_content_type = 'video/mp4'

        response_headers = {
            'Content-Type': detected_content_type,
            'Accept-Ranges': 'bytes',
        }
        if 'Content-Length' in req.headers:
            response_headers['Content-Length'] = req.headers['Content-Length']
        if 'Content-Range' in req.headers:
            response_headers['Content-Range'] = req.headers['Content-Range']

        status_code = req.status_code if req.status_code in [200, 206] else 200
        result = Response(generate_content(), status=status_code, headers=response_headers)
        result.call_on_close(req.close)
        result.call_on_close(stream_session.close)
        return result


    _yaml_settings = {}

    @classmethod
    def set_yaml_settings(cls, settings):
        cls._yaml_settings = settings if settings is not None else {}
        # logger.debug(f"Global parsing rules updated. Generic: {len(cls._parsing_rules.get('generic_rules', []))}, Censored: {len(cls._parsing_rules.get('censored_special_rules', []))}")


    DEFAULT_UNCEN_IMAGE_RULES = [
        {'이름': 'uncen_year4', '모듈': 'uncensored', '레이블': r'(1pon|10mu|carib|paco)', '서브경로': '{year4}', '폴더포맷': '{label}/{year4}'},
        {'이름': 'uncen_num_3_7', '모듈': 'uncensored', '레이블': r'(fc2)', '서브경로': '{num_3_7}', '폴더포맷': '{label}/{num_3_7}'},
        {'이름': 'uncen_num_2_4', '모듈': 'uncensored', '레이블': r'(heyzo)', '서브경로': '{num_2_4}', '폴더포맷': '{label}/{num_2_4}'},
    ]

    @classmethod
    def get_image_relative_dir(cls, domain, category, stem, studio="", year=1900, label="", entity=None):
        """
        카테고리/도메인 및 UI 설정을 기반으로
        실제 로컬 저장 폴더 경로와 서빙 URL Prefix를 단일 소스에서 결정합니다.
        """
        if not category:
            logger.error("[SiteAvBase] get_server_folder_and_prefix: category 인자가 누락되었습니다.")
            return None, None

        target_cat = str(category).strip().upper()
        if target_cat == 'JAV_CEN': module_prefix = 'jav_censored'
        elif target_cat == 'JAV_UNCEN': module_prefix = 'jav_uncensored'
        elif target_cat == 'WESTERN': module_prefix = 'western'
        else: module_prefix = str(domain or 'jav_censored').lower()

        setting_source = cls.MetadataSetting if cls.MetadataSetting else P.ModelSetting

        clean_stem = str(stem or '').strip()
        stem_parts = clean_stem.split('-', 1) if '-' in clean_stem else [clean_stem, '']
        base_label = str(label or getattr(entity, 'label', '') or stem_parts[0] or '').strip().upper()

        number_part_raw = stem_parts[1] if len(stem_parts) > 1 else ''
        if not number_part_raw:
            num_match = re.search(r'\d+', clean_stem)
            number_part_raw = num_match.group(0) if num_match else ''

        main_number_part = re.split(r'[-_\s]', number_part_raw, 1)[0] if number_part_raw else ''

        year_val = int(year) if year and int(year) != 1900 else 0
        if year_val == 0 and len(main_number_part) == 6 and main_number_part.isdigit():
            yy_part = int(main_number_part[4:6])
            year_val = (2000 + yy_part) if yy_part < 50 else (1900 + yy_part)

        year4_str = str(year_val) if year_val else "0000"
        yymm_str = f"{main_number_part[4:6]}{main_number_part[:2]}" if (len(main_number_part) == 6 and main_number_part.isdigit()) else "0000"

        safe_studio = re.sub(r'[^A-Za-z0-9가-힣]', '_', studio or getattr(entity, 'studio', '') or 'Unknown').strip('_') or 'Unknown'
        studio_1 = safe_studio[0].upper() if safe_studio else 'ETC'
        if studio_1.isdigit(): studio_1 = '09'

        label_1 = base_label[0] if base_label else 'ETC'
        if base_label.startswith('741') or label_1.isdigit():
            label_1 = '09'

        data_tokens = {
            'label': base_label,
            'label_1': label_1,
            'label_lower': base_label.lower(),
            'studio': safe_studio,
            'studio_1': studio_1,
            'studio_lower': safe_studio.lower(),
            'year': str(year_val) if year_val else "",
            'year4': year4_str,
            'yymm': yymm_str,
            'code': clean_stem.upper(),
            'code_lower': clean_stem.lower(),
        }

        # 동적 {num_X_Y} 토큰 처리
        if main_number_part:
            for x in range(1, 10):
                for y in range(1, 10):
                    data_tokens[f'num_{x}_{y}'] = main_number_part.zfill(y)[:x]

        # 카테고리별 포맷 결정 (일반 파일용 meta_custom_path는 제외하고 UI 설정과 조합)
        if target_cat == 'JAV_CEN':
            save_fmt = setting_source.get("jav_censored_image_server_save_format") or "jav/cen/{label_1}/{label}"

        elif target_cat == 'JAV_UNCEN':
            uncen_base_fmt = setting_source.get("jav_uncensored_image_server_save_format") or "jav/uncen/{label}"
            clean_uncen_fmt = uncen_base_fmt.strip('/\\').replace('\\', '/')

            # 레이블별 하위 특화 서브 경로 규칙 탐색
            matched_sub_path = None
            for def_rule in cls.DEFAULT_UNCEN_IMAGE_RULES:
                if re.search(def_rule['레이블'], base_label, re.IGNORECASE):
                    matched_sub_path = def_rule.get('서브경로')
                    if not matched_sub_path and def_rule.get('폴더포맷') and '{label}' in def_rule['폴더포맷']:
                        matched_sub_path = def_rule['폴더포맷'].split('{label}', 1)[1].lstrip('/\\')
                    break

            # UI 설정 포맷이 {label}로 끝날 경우 하위 특화 서브 경로와 조합
            if clean_uncen_fmt.endswith('{label}') and matched_sub_path:
                save_fmt = f"{clean_uncen_fmt}/{matched_sub_path}"
                # logger.debug(f"[SiteAvBase] Uncensored 이미지 포맷 조합 적용: {clean_uncen_fmt} + /{matched_sub_path} -> {save_fmt}")
            else:
                save_fmt = clean_uncen_fmt

        elif target_cat == 'WESTERN':
            save_fmt = setting_source.get("western_image_server_save_format") or "western/scenes/{studio_1}/{studio}"
        elif target_cat == 'MOVIE':
            save_fmt = "movie/{year4}"
        elif target_cat in ['KTV', 'FTV']:
            save_fmt = f"tv/{target_cat.lower()}"
        else:
            save_fmt = f"{domain}/{target_cat.lower()}"

        rel_dir = save_fmt.format_map(data_tokens).strip('/\\').replace('\\', '/')
        rel_dir = rel_dir.replace('\\', '/').strip('/')
        if '..' in rel_dir.split('/'):
            raise ValueError('Image folder format must remain inside the storage root')
        return rel_dir


    @classmethod
    def get_server_folder_and_prefix(cls, domain, category, stem, studio="", year=1900, label="", entity=None):
        setting = cls.MetadataSetting if cls.MetadataSetting else P.ModelSetting
        rel_dir = cls.get_image_relative_dir(domain, category, stem, studio, year, label, entity)
        local_root = setting.get('jav_censored_image_server_local_path') or os.path.join(path_data, 'images')
        server_url = setting.get('jav_censored_image_server_url') or f"{F.SystemModelSetting.get('ddns')}/images"
        return os.path.join(local_root, rel_dir.replace('/', os.path.sep)), f"{server_url.rstrip('/')}/{rel_dir}"


    @classmethod
    def set_config(cls, db):
        cls.sync_site_default_headers()

        if cls.session is None:
            cls.session = cls.get_session()
        else:
            cls.session.close()
            cls.session = cls.get_session()

        cls.MetadataSetting = db
        cls.config = {}

        # 모듈 종류에 따라 설정 키 접두사를 결정
        if cls.module_char == 'C':
            module_type = 'jav_censored'
        elif cls.module_char == 'W':
            module_type = 'western'
        else:
            module_type = 'jav_uncensored'

        # 공통 설정은 항상 jav_censored의 것을 따르도록 강제
        common_config_prefix = 'jav_censored'

        use_proxy_key = f"{module_type}_{cls.site_name}_use_proxy" if cls.module_char != 'W' else f"western_use_proxy"
        proxy_url_key = f"{module_type}_{cls.site_name}_proxy_url" if cls.module_char != 'W' else f"western_proxy_url"

        parsing_rules = cls._yaml_settings.get('jav_parsing_rules', {})
        image_settings = cls._yaml_settings.get('jav_image_settings', {})
        misc_settings = cls._yaml_settings.get('jav_misc_settings', {})

        cls.config.update({
            # 공통 설정
            "image_mode": db.get(f'{module_type}_image_mode') or db.get(f'{common_config_prefix}_image_mode') or "ff_proxy",
            "trans_option": db.get(f'{common_config_prefix}_trans_option') or "using",
            "use_extras": db.get_bool(f'{common_config_prefix}_use_extras'),
            "max_arts": db.get_int(f'{common_config_prefix}_art_count'),
            "use_imagehash": db.get_bool(f'{common_config_prefix}_use_imagehash'),
            "selenium_url": db.get(f'{common_config_prefix}_selenium_url') or "",
            "selenium_driver_type": db.get(f'{common_config_prefix}_selenium_driver_type') or "chrome",
            "flaresolverr_url": db.get(f'{common_config_prefix}_flaresolverr_url') or "",

            # 이미지 서버 관련 공통 설정
            "image_server_local_path": db.get(f'{common_config_prefix}_image_server_local_path') or "",
            "image_server_url": db.get(f'{common_config_prefix}_image_server_url') or "",
            "image_server_rewrite": db.get_bool(f'{common_config_prefix}_image_server_rewrite'),
            "image_save_mode": db.get(f'{common_config_prefix}_image_save_mode') or "jpeg",
            "censored_image_format": db.get('jav_censored_image_server_save_format') or "",
            "uncensored_image_format": db.get('jav_uncensored_image_server_save_format') or "",
            "western_image_format": db.get('western_image_server_save_format') or "/western/{studio}",

            # 사이트별 설정 (각 모듈 타입에 맞는 값을 사용)
            "use_proxy": db.get_bool(use_proxy_key),
            "proxy_url": db.get(proxy_url_key) or "",

            # 파싱 규칙 설정
            "generic_parser_rules": parsing_rules.get('generic_rules', []),
            "censored_parser_rules": parsing_rules.get('censored_special_rules', []),
            "uncensored_parser_rules": parsing_rules.get('uncensored_special_rules', []),

            # 이미지 임계값 설정
            "hq_poster_threshold_strict": image_settings.get('hq_poster_threshold_strict', 10),
            "hq_poster_threshold_normal": image_settings.get('hq_poster_threshold_normal', 30),

            # Selenium 타임아웃 설정
            "selenium_timeout": misc_settings.get('selenium_timeout', 10),

            # 스마트 크롭 설정 (Face)
            "use_smart_crop": db.get_bool(f'{common_config_prefix}_use_smart_crop'),
            "face_landmarker_model_path": db.get(f'{common_config_prefix}_face_landmarker_model_path'),
            "smart_crop_face_threshold": float(image_settings.get('smart_crop_face_threshold', 0.5)),
            "smart_crop_face_rescue_threshold": float(image_settings.get('smart_crop_face_rescue_threshold', 0.3)),

            # 스마트 크롭 설정 (Pose)
            "use_pose_landmarker": db.get_bool(f'{common_config_prefix}_use_pose_landmarker'), 
            "pose_landmarker_model_path": db.get(f'{common_config_prefix}_pose_landmarker_model_path'),
            "smart_crop_body_threshold": float(image_settings.get('smart_crop_body_threshold', 0.5)),

            "smart_crop_face_weight_min": float(image_settings.get('smart_crop_face_weight_min', 0.3)),
            "smart_crop_face_weight_max": float(image_settings.get('smart_crop_face_weight_max', 0.8)),

            "use_ollama": db.get_bool(f'{common_config_prefix}_use_ollama'),
            "ollama_url": db.get(f'{common_config_prefix}_ollama_url'),
            "ollama_model": db.get(f'{common_config_prefix}_ollama_model'),
            "ollama_temp": float(db.get(f'{common_config_prefix}_ollama_temp') or 0.2),
            "ollama_top_p": float(db.get(f'{common_config_prefix}_ollama_top_p') or 0.95),
            "ollama_top_k": int(db.get(f'{common_config_prefix}_ollama_top_k') or 40),
            "ollama_repeat_penalty": float(db.get(f'{common_config_prefix}_ollama_repeat_penalty') or 1.15),
            "ollama_num_ctx": int(db.get(f'{common_config_prefix}_ollama_num_ctx') or 2048),
            "ollama_system_prompt": db.get(f'{common_config_prefix}_ollama_system_prompt'),
        })
        # censored_rules_count = len(cls.config.get('censored_parser_rules', {}).get('custom_rules', []))
        # uncensored_rules_count = len(cls.config.get('uncensored_parser_rules', {}).get('custom_rules', []))
        # logger.debug(f"[{cls.site_name}] Config loaded. Censored rules: {censored_rules_count}, Uncensored rules: {uncensored_rules_count}")


    # endregion
    ################################################


    ################################################
    # region 이미지 처리 관련

    @classmethod
    def imopen(cls, img_src):
        if isinstance(img_src, Image.Image):
            return img_src
            
        if not img_src or not isinstance(img_src, str):
            return None

        display_src = '[remote image]' if is_public_scope() else img_src

        # 이미지 서버 URL인 경우 인터넷(HTTP)을 타지 않고 로컬 디스크에서 즉시 로드
        try:
            disk_path = cls._local_image_path(img_src)
        except (ValueError, TypeError):
            return None

        if disk_path is not None:
            if os.path.isfile(disk_path):
                try:
                    img = Image.open(disk_path)
                    img.load()
                    return img
                except Exception as e_local:
                    logger.debug('[%s] imopen 로컬 파일 로드 예외: %s (%s)', cls.site_name, display_src, e_local)

        # 순수 원격 원본 URL일 때만 네트워크 요청 수행
        if img_src.startswith("http"):
            try:
                res = cls.get_response(img_src, timeout=6, max_retries=2)
                if not res or res.status_code != 200:
                    logger.debug(f"[{cls.site_name}] imopen failed: Status {res.status_code if res is not None else 'None'} for {display_src}")
                    return None
                    
                img = Image.open(BytesIO(res.content))
                img.load()
                return img
                
            except SSRFRejected:
                raise
            except UnidentifiedImageError:
                logger.warning(f"[{cls.site_name}] imopen: Not a valid image file. URL: {display_src}")
                return None
            except Exception as e:
                logger.exception('[%s] imopen exception for %s', cls.site_name, display_src)
                return None
        else:
            try:
                img = Image.open(img_src)
                img.load() 
                return img
            except (FileNotFoundError, OSError, UnidentifiedImageError) as e:
                logger.warning(f"[{cls.site_name}] imopen local file failed: {display_src} ({e})")
                return None


    @classmethod
    def default_jav_image(cls, image_url, mode=None):
        if mode == 'merge_covers':
            # Reconstruct display-only composites on demand; never publish a
            # reference to a temporary merge file or enter a storage journal.
            import json
            merged = None
            try:
                covers = json.loads(image_url)
                if not isinstance(covers, list) or len(covers) != 2 or not all(
                        isinstance(url, str) and url.startswith(('http://', 'https://')) for url in covers):
                    abort(400)
                if is_public_scope():
                    from ..ssrf_guard import unwrap_image_url
                    covers = [unwrap_image_url(cover) for cover in covers]
                    for cover in covers:
                        # Validate the whole batch before the first cover fetch.
                        validate(cover)
                merged = cls._merge_covers(*covers)
                if not merged:
                    abort(502)
                with Image.open(merged) as image:
                    image.load()
                    mime = Image.MIME.get(image.format)
                    if not mime: abort(415)
                with open(merged, 'rb') as fp:
                    return Response(fp.read(), mimetype=mime)
            finally:
                if merged and os.path.isfile(merged):
                    os.remove(merged)
        res = cls.get_response(image_url, verify=False, timeout=8, max_retries=2)

        if res is None:
            P.logger.error(f"image_proxy: SiteUtil.get_response returned None for URL: [remote image]")
            abort(404)
            return

        if res.status_code != 200:
            P.logger.warning(f"image_proxy: Received status code {res.status_code} for URL: [remote image]")
            abort(res.status_code if res.status_code >= 400 else 500)
            return

        content_type_header = res.headers.get('Content-Type', '').lower()
        content_bytes = res.content
        try:
            bytes_im = BytesIO(content_bytes)
            im = Image.open(bytes_im)
            im.load()
            imformat = im.format

            if imformat not in ('JPEG', 'PNG', 'WEBP', 'GIF'):
                raise ValueError('미지원 이미지 형식: ' + str(imformat))
            mimetype = Image.MIME.get(imformat)
            if not mode:
                payload, _, _, mime = cls.image_output(content_bytes)
                im.close()
                return Response(payload, mimetype=mime)

        except UnidentifiedImageError as e:
            P.logger.error(f"image_proxy: 원격 응답을 이미지로 읽지 못함. 응답 형식: {content_type_header}")
            P.logger.error(f"image_proxy: 이미지 읽기 실패 원인: {e}")
            abort(400)
            return
        except Exception as e_pil:
            P.logger.error(f"image_proxy: General PIL error for URL: [remote image]: {e_pil}")
            P.logger.error(traceback.format_exc())
            abort(500)
            return

        if mode == 'smart_crop':
            # 비율 판정 및 안전 가드는 _smart_crop_image 내부에서 통합 처리
            cropped = cls._smart_crop_image(im)
            if cropped:
                im = cropped
            mode = None

        if mode is not None and mode.startswith("crop_"):
            operations = mode.replace("crop_", "").split('_')

            # 비율 정보 확인 및 추출
            aspect_ratio = 1.4225
            if operations and operations[-1].replace('.', '', 1).isdigit():
                try:
                    aspect_ratio = float(operations.pop())
                except ValueError:
                    pass

            processed_im = im
            is_first_op = True
            num_ops = len(operations)

            for op in operations:
                new_im = None
                if op == 'lb':
                    width, height = processed_im.size
                    margin = int(height * 0.0533)
                    new_im = processed_im.crop((0, margin, width, height - margin))
                elif op in ['r', 'l'] and is_first_op and num_ops > 1:
                    width, height = processed_im.size
                    box = (width / 2, 0, width, height) if op == 'r' else (0, 0, width / 2, height)
                    new_im = processed_im.crop(box)
                else:
                    new_im = SiteUtilAv.imcrop(processed_im, position=op, aspect_ratio=aspect_ratio)

                if processed_im is not im:
                    processed_im.close()
                processed_im = new_im

                if processed_im is None:
                    logger.warning(f"Cropping failed at operation '{op}' for mode '{mode}'. Using original image.")
                    if im.fp: im.fp.seek(0)
                    processed_im = im
                    break

                is_first_op = False

            im = processed_im

        try:
            payload, _, _, mime = cls.image_output(im, image_format=imformat)
            return Response(payload, mimetype=mime)
        finally:
            im.close()


    @classmethod
    def pil_to_response(cls, pil, format="JPEG", mimetype='image/jpeg'):
        payload, _, _, mime = cls.image_output(pil, image_format=format)
        return Response(payload, mimetype=mime)


    @staticmethod
    def set_image_storage_state(entity, status, reason='', mode=None):
        extra = entity.get('extra_info') if isinstance(entity, dict) else getattr(entity, 'extra_info', None)
        extra = dict(extra) if isinstance(extra, dict) else {}
        previous = extra.get('_image_storage_state')
        previous = previous if isinstance(previous, dict) else {}
        extra['_image_storage_state'] = {'mode': mode or previous.get('mode') or '', 'status': status, 'reason': reason}
        if status == 'failed':
            extra['storage_error'] = True
        else:
            extra.pop('storage_error', None)
        if isinstance(entity, dict):
            entity['extra_info'] = extra
        else:
            entity.extra_info = extra

    @classmethod
    def image_storage_error(cls, entity, include_actors=True):
        extra = entity.get('extra_info') if isinstance(entity, dict) else getattr(entity, 'extra_info', None)
        extra = extra if isinstance(extra, dict) else {}
        state = extra.get('_image_storage_state') or {}
        if not isinstance(state, dict):
            return '이미지 저장소 처리 상태를 확인할 수 없습니다.'
        if extra.get('storage_error') or (state and state.get('status') != 'complete'):
            return state.get('reason') or '이미지 처리가 완료되지 않았습니다.'
        actors = entity.get('actor', []) if isinstance(entity, dict) else getattr(entity, 'actor', [])
        if include_actors:
            for actor in actors or []:
                error = cls.image_storage_error(actor, include_actors=False)
                if error:
                    return '인물 이미지: ' + error
        return ''

    @classmethod
    def sanitize_incomplete_images(cls, entity):
        """Keep metadata and confirmed assets when a media attempt is incomplete."""
        if not isinstance(entity, dict):
            return entity
        extra = entity.get('extra_info')
        extra = extra if isinstance(extra, dict) else {}
        state = extra.get('_image_storage_state') or {}
        own_error = bool(extra.get('storage_error') or (state and
                         (not isinstance(state, dict) or state.get('status') != 'complete')))
        if own_error and ('actor_idx' in entity or 'person_idx' in entity):
            entity['thumb'] = ''
            entity['thumb_url'] = ''
            return entity
        if own_error:
            observations = [a for a in extra.get('_storage_media') or [] if isinstance(a, dict) and a.get('url') and
                            a.get('relative_path') and (a.get('gdrive_fileid') or
                            (isinstance(state, dict) and state.get('mode') == 'image_server'))]
            allowed = {a['url'] for a in observations}
            # Storage paths are certified separately from original site URLs.
            if not isinstance(state, dict) or state.get('mode') not in ('ff_proxy', 'discord_proxy'):
                entity['thumb'] = [t for t in entity.get('thumb') or [] if isinstance(t, dict) and t.get('value') in allowed]
                entity['fanart'] = [u for u in entity.get('fanart') or [] if u in allowed]
                if 'media' in entity:
                    entity['media'] = [a for a in entity.get('media') or [] if isinstance(a, dict) and
                                       (a.get('media_type') not in ('poster', 'landscape', 'fanart') or a.get('url') in allowed)]
                for key in ('poster_url', 'landscape_url'):
                    if entity.get(key) not in allowed:
                        entity[key] = ''
                    if extra.get(key) not in allowed:
                        extra.pop(key, None)
            else:
                entity['thumb'] = [t for t in entity.get('thumb') or [] if isinstance(t, dict) and t.get('value')]
                entity['fanart'] = [u for u in entity.get('fanart') or [] if u]
            extra['_storage_media'] = observations
        for actor in entity.get('actor') or []:
            if isinstance(actor, dict):
                cls.sanitize_incomplete_images(actor)
        return entity

    @classmethod
    def record_completed_image_assets(cls, entity, decision_data):
        mode = decision_data.get('image_mode')
        if mode not in ('gdrive', 'image_server'):
            return []
        observations = []
        paths = decision_data.get('_stored_image_paths', {})
        local = decision_data.get('image_server_paths') or {}
        prefix = str(local.get('url_prefix') or '').rstrip('/') + '/'
        from urllib.parse import unquote, urlsplit
        root_url = str(cls.config.get('image_server_url') or '').rstrip('/')
        assets = [(getattr(t, 'aspect', None), getattr(t, 'value', None), 0) for t in entity.thumb or []]
        assets += [('fanart', url, idx) for idx, url in enumerate(entity.fanart or [])]
        for kind, url, idx in assets:
            if not url:
                continue
            fid = ''
            if mode == 'gdrive':
                match = re.search(r'[?&]id=([^&]+)', str(url))
                fid = match.group(1) if match else ''
                relative = paths.get(fid) if fid else ''
            else:
                if not local.get('target_folder') or not str(url).startswith(prefix):
                    continue
                filename = unquote(urlsplit(str(url)[len(prefix):]).path)
                target = os.path.join(local['target_folder'], filename)
                if not os.path.isfile(target) or os.path.getsize(target) == 0:
                    continue
                from metadata.util_metadata import MetaUtil
                MetaUtil.validate_image_local_target(target, MetaUtil.image_local_root())
                relative = os.path.relpath(target, MetaUtil.image_local_root()).replace(os.sep, '/')
            if relative:
                observations.append(dict(media_type=kind or 'poster', url=url, gdrive_fileid=fid,
                    relative_path=relative, is_user='_user.' in relative.rsplit('/', 1)[-1].lower(),
                    sort_order=idx, source='gdrive' if mode == 'gdrive' else 'site'))
        if not isinstance(entity.extra_info, dict):
            entity.extra_info = {}
        entity.extra_info['_storage_media'] = observations
        return observations

    @classmethod
    def process_image_data(cls, entity, raw_image_urls, ps_url_from_cache, extra_opts=None, **kwargs):
        """Join all media/translation work before metadata can be saved or published."""
        opts = dict(extra_opts or {})
        opts.update(kwargs)
        cls.start_translation_work(entity)
        video_job = None
        video_data = None
        original_video = {}
        if opts.get('_parallel_media') and not opts.get('is_validating'):
            try:
                from metadata.util_preview import MetaPreviewUtil
                video_data = copy.deepcopy(entity.as_dict())
                for key in ('trailer', 'trailer_url'):
                    if key in entity.__dict__:
                        video_data[key] = copy.deepcopy(entity.__dict__[key])
                video_data['original'] = copy.deepcopy(getattr(entity, 'original', None) or {})
                video_data.setdefault('extra_info', {}).pop('_media_replacements', None)
                original_video = copy.deepcopy(video_data.get('original') or {})
                video_opts = dict(opts)
                video_opts.pop('_parallel_media', None)
                video_opts['_defer_extras'] = True
                category = 'WESTERN' if cls.module_char == 'W' else 'JAV_UNCEN' if cls.module_char == 'E' else 'JAV_CEN'
                video_job = _AvTask('video', lambda: MetaPreviewUtil.complete_media(
                    video_data, category, video_opts.get('media_path'), options=video_opts))
            except Exception:
                logger.exception('[%s] 영상 병렬 작업 시작 실패, 후속 직렬 처리 사용', cls.site_name)
        try:
            return cls._process_image_data(entity, raw_image_urls, ps_url_from_cache, extra_opts=opts)
        finally:
            cls.finish_translation_work(entity)
            if video_job is not None:
                try:
                    report = video_job.result()
                    extra = video_data.get('extra_info') or {}
                    for key in ('source_video_path', 'trailer_video', 'preview_clip', 'trailer', 'trailer_url', 'extras'):
                        if key in extra:
                            entity.extra_info[key] = copy.deepcopy(extra[key])
                        else:
                            entity.extra_info.pop(key, None)
                    errors = dict(entity.extra_info.get('media_errors') or {})
                    for key in ('video', 'trailer', 'preview'):
                        errors.pop(key, None)
                        if key in (extra.get('media_errors') or {}):
                            errors[key] = copy.deepcopy(extra['media_errors'][key])
                    if errors:
                        entity.extra_info['media_errors'] = errors
                    else:
                        entity.extra_info.pop('media_errors', None)
                    entity.extra_info.setdefault('_media_replacements', []).extend(extra.get('_media_replacements') or [])
                    for key in ('extras', 'trailer', 'trailer_url'):
                        if key in (video_data.get('original') or {}):
                            entity.original[key] = copy.deepcopy(video_data['original'][key])
                        elif key in original_video:
                            entity.original.pop(key, None)
                    for key in ('trailer', 'trailer_url'):
                        if key in video_data:
                            setattr(entity, key, copy.deepcopy(video_data[key]))
                        elif key in entity.__dict__:
                            setattr(entity, key, None)
                    entity.extras = [EntityExtra(entry.get('content_type', 'trailer'),
                        entry.get('title', ''), entry.get('mode', 'mp4'), entry.get('content_url', ''),
                        premiered=entry.get('premiered'), thumb=entry.get('thumb'))
                        for entry in video_data.get('extras') or [] if isinstance(entry, dict)]
                    entity.extra_info['_parallel_video_report'] = report
                except Exception:
                    logger.exception('[%s] 영상 병렬 결과 수집 실패, 후속 직렬 처리 사용', cls.site_name)

    @classmethod
    def _process_image_data(cls, entity, raw_image_urls, ps_url_from_cache, extra_opts=None, **kwargs):
        opts = dict(extra_opts or {})
        opts.update(kwargs)

        is_validating = opts.get('is_validating', False)
        is_rescued = opts.get('is_rescued', False)

        if is_validating:
            if raw_image_urls.get('ps'): 
                entity.thumb.append(EntityThumb(aspect="poster", value=raw_image_urls['ps']))
            if raw_image_urls.get('pl'): 
                entity.thumb.append(EntityThumb(aspect="landscape", value=raw_image_urls['pl']))
            return entity

        if not hasattr(entity, 'original') or entity.original is None:
            entity.original = {}

        existing_orig_thumb = entity.original.get('thumb') if isinstance(entity.original.get('thumb'), dict) else {}
        
        raw_ps_candidate = ps_url_from_cache or existing_orig_thumb.get('ps_url') or raw_image_urls.get('ps') or ''
        raw_p_candidate = raw_image_urls.get('poster') or ''
        raw_pl_candidate = raw_image_urls.get('pl') or ''

        if not raw_pl_candidate:
            existing_pl = existing_orig_thumb.get('landscape') or ''
            if (
                isinstance(existing_pl, str) and existing_pl.startswith(('http://', 'https://')) and
                '/metadata/normal/' not in existing_pl and '_pl_user.' not in existing_pl
            ):
                raw_pl_candidate = existing_pl

        # 로컬 임시 파일 경로인 경우 원본 포스터에서 제외
        if isinstance(raw_p_candidate, str) and (raw_p_candidate.startswith('/data/tmp') or raw_p_candidate.startswith('temp_poster_') or (not raw_p_candidate.startswith('http') and not raw_p_candidate.startswith('//'))):
            raw_p_candidate = ''

        entity.original['thumb'] = {
            'ps_url': raw_ps_candidate,
            'poster': raw_p_candidate,
            'landscape': raw_pl_candidate
        }
        
        if 'arts' in raw_image_urls:
            entity.original['fanart'] = list(raw_image_urls.get('arts') or [])

        image_mode = cls.config.get('image_mode')
        cls.set_image_storage_state(entity, 'pending', mode=image_mode)
        temp_filepath_to_clean = None
        merged_filepath = None

        try:
            # --- 1. 결정에 필요한 모든 정보 수집 (Decision Data) ---
            decision_data = {
                'refresh_owner': opts.get('_refresh_owner'),
                'raw_urls': raw_image_urls,
                'ps_url': ps_url_from_cache,
                'ui_code': entity.ui_code,
                'site_name': cls.site_name,
                'site_config': cls.config,
                'image_mode': image_mode,
                'content_type': getattr(entity, 'content_type', None),
                'image_server_paths': {'target_folder': None, 'url_prefix': None},
                'user_files_exist': {'poster': False, 'landscape': False},
                'system_files_exist': {'poster': False, 'landscape': False, 'arts': 0},
                'rewrite_flag': True,
                'is_rescued': is_rescued
            }

            target_cat = 'JAV_UNCEN' if cls.module_char == 'E' else ('WESTERN' if cls.module_char == 'W' else 'JAV_CEN')
            domain_name = 'western' if cls.module_char == 'W' else ('jav_uncensored' if cls.module_char == 'E' else 'jav_censored')
            code_lower = (entity.ui_code or '').lower()

            # 로컬 이미지 서버 전용 파이프라인 (로컬 디스크 경로 기준)
            if image_mode == 'image_server' and entity.ui_code:
                stem = entity.ui_code or getattr(entity, 'originaltitle', '') or entity.code
                year_val = getattr(entity, 'year', 1900) or 1900
                studio_val = getattr(entity, 'studio', '') or ''
                label_val = getattr(entity, 'label', '') or ''

                target_folder, url_prefix = cls.get_server_folder_and_prefix(
                    domain=domain_name,
                    category=target_cat,
                    stem=stem,
                    studio=studio_val,
                    year=year_val,
                    label=label_val,
                    entity=entity
                )

                if target_folder and url_prefix:
                    decision_data['image_server_paths'] = {'target_folder': target_folder, 'url_prefix': url_prefix}
                    supported_extensions = ['jpg', 'jpeg', 'png', 'webp', 'gif']

                    if os.path.exists(target_folder):
                        for ext in supported_extensions:
                            user_poster_filename = f"{code_lower}_p_user.{ext}"
                            if os.path.exists(os.path.join(target_folder, user_poster_filename)):
                                decision_data['user_files_exist']['poster'] = user_poster_filename
                                logger.debug(f"[{cls.site_name}] [ImageServer] 유저 포스터 파일 감지: {user_poster_filename}")
                                break

                        for ext in supported_extensions:
                            user_landscape_filename = f"{code_lower}_pl_user.{ext}"
                            if os.path.exists(os.path.join(target_folder, user_landscape_filename)):
                                decision_data['user_files_exist']['landscape'] = user_landscape_filename
                                logger.debug(f"[{cls.site_name}] [ImageServer] 유저 랜드스케이프 파일 감지: {user_landscape_filename}")
                                break

                        for kind, suffix in (('poster', 'p'), ('landscape', 'pl')):
                            names = [name for name in os.listdir(target_folder) if re.fullmatch(
                                re.escape(code_lower + '_' + suffix) + r'\.(?:jpe?g|png|webp|gif)', name, re.I)]
                            if len(names) == 1: decision_data['system_files_exist'][kind] = names[0]

                        arts_count = len([f for f in os.listdir(target_folder) if f.startswith(f"{code_lower}_art_")])
                        decision_data['system_files_exist']['arts'] = arts_count

            # 구글 드라이브 전용 파이프라인 (원격 상대경로 및 File ID)
            elif image_mode == 'gdrive' and entity.ui_code:
                from metadata.util_metadata import MetaUtil

                stem = entity.ui_code or getattr(entity, 'originaltitle', '') or entity.code
                year_val = getattr(entity, 'year', 1900) or 1900
                studio_val = getattr(entity, 'studio', '') or ''
                label_val = getattr(entity, 'label', '') or ''

                clean_rel_dir = cls.get_image_relative_dir(
                    domain_name, target_cat, stem, studio=studio_val, year=year_val,
                    label=label_val, entity=entity
                )

                # 마운트 캐시 지연 없이 Rclone으로 대상 원격 폴더를 직접 스캔
                remote_files = MetaUtil.query_gdrive_remote_dir_files(clean_rel_dir, category=target_cat, code_lower=code_lower, strict=True)

                supported_extensions = ['jpg', 'jpeg', 'png', 'webp', 'gif']
                user_p_fid = None
                user_pl_fid = None

                for ext in supported_extensions:
                    cand_name = f"{code_lower}_p_user.{ext}"
                    if cand_name in remote_files:
                        user_p_fid = remote_files[cand_name]
                        logger.info(f"[{cls.site_name}] [GDrive] 원격 유저 포스터 발견: {cand_name} (FileID: {user_p_fid})")
                        break

                for ext in supported_extensions:
                    cand_name = f"{code_lower}_pl_user.{ext}"
                    if cand_name in remote_files:
                        user_pl_fid = remote_files[cand_name]
                        logger.info(f"[{cls.site_name}] [GDrive] 원격 유저 랜드스케이프 발견: {cand_name} (FileID: {user_pl_fid})")
                        break

                decision_data['gdrive_data'] = {
                    'rel_dir': clean_rel_dir,
                    'remote_files': remote_files,
                    'user_p_fid': user_p_fid,
                    'user_pl_fid': user_pl_fid,
                    'system_p_fid': None,
                    'system_pl_fid': None,
                    'system_arts_count': len([f for f in remote_files if f.startswith(f"{code_lower}_art_")])
                }

                groups = getattr(remote_files, 'rows_by_name', {})
                for suffix in ('p', 'pl'):
                    names = [name for name in remote_files if re.fullmatch(
                        re.escape(code_lower + '_' + suffix) + r'\.(?:jpe?g|png|webp|gif)', name, re.I)]
                    if len(names) == 1 and len(groups.get(names[0].casefold(), [None])) == 1:
                        decision_data['gdrive_data']['system_' + suffix + '_fid'] = remote_files[names[0]]

                module_prefix = 'jav_censored' if cls.module_char == 'C' else 'jav_uncensored'
                rewrite_str = cls.MetadataSetting.get(f'{module_prefix}_image_server_rewrite')
                if rewrite_str is None:
                    rewrite_str = cls.MetadataSetting.get('jav_censored_image_server_rewrite')
                decision_data['rewrite_flag'] = (rewrite_str == 'True')

            decision_data['rewrite_flag'] = bool(cls.config.get('image_server_rewrite'))
            if 'reuse_existing_media' in opts and image_mode in ('gdrive', 'image_server'):
                decision_data['rewrite_flag'] = not opts['reuse_existing_media']

            # --- 2. 이미지 소스 결정 위임 ---
            decision_data['final_image_sources'] = cls.determine_final_image_sources(decision_data)
            temp_filepath_to_clean = decision_data['final_image_sources'].get('temp_poster_filepath')

            original_poster_source = (
                decision_data['final_image_sources'].get('original_poster_source') or ''
            )
            image_server_url = str(cls.config.get('image_server_url') or '').rstrip('/')
            generated_image_prefix = str(
                decision_data.get('image_server_paths', {}).get('url_prefix') or ''
            ).rstrip('/')
            if (
                not isinstance(original_poster_source, str) or
                not original_poster_source.startswith(('http://', 'https://')) or
                '/metadata/normal/' in original_poster_source or
                '_p_user.' in original_poster_source or
                (image_server_url and original_poster_source.startswith(image_server_url)) or
                (generated_image_prefix and original_poster_source.startswith(generated_image_prefix))
            ):
                original_poster_source = ''
            entity.original['thumb']['poster'] = original_poster_source

            sources = decision_data['final_image_sources']
            covers = raw_image_urls.get('merge_covers')
            if covers and not sources.get('skip_landscape_download'):
                merged_filepath = cls._merge_covers(*covers)
                if merged_filepath:
                    sources['landscape_source'] = merged_filepath

            # --- 3. 최종 이미지 정보 생성 위임 ---
            from metadata.util_metadata import MetaUtil
            MetaUtil.prepare_image_replacements(entity, decision_data)
            cls.finalize_images_for_entity(entity, decision_data)

        except Exception as e:
            from metadata.util_runtime import redact_diagnostic, storage_logger
            cls.set_image_storage_state(entity, 'failed', str(redact_diagnostic(e)))
            storage_logger(logger).exception('[ImageUtil] [%s/%s] 이미지 소스 결정/준비 실패', cls.module_char, entity.code)
        finally:
            if merged_filepath and os.path.exists(merged_filepath):
                os.remove(merged_filepath)
            if temp_filepath_to_clean and os.path.exists(temp_filepath_to_clean):
                try:
                    os.remove(temp_filepath_to_clean)
                except Exception as e_remove:
                    logger.error(f"임시 이미지 파일 정리 실패: {temp_filepath_to_clean} — {e_remove}")

        return entity


    # --- 이미지 소스 결정 ---
    @classmethod
    def determine_final_image_sources(cls, decision_data):
        from metadata.util_metadata import MetaUtil
        """
        명시된 모든 조건을 반영하여 포스터, 랜드스케이프, 팬아트 소스를 최종 결정합니다.
        """
        # --- 1. 모든 로직에서 공통으로 사용할 변수 선언 ---
        ui_code = decision_data['ui_code']
        image_mode = decision_data['image_mode']
        raw_urls = decision_data.get('raw_urls', {})
        ps_url = decision_data.get('ps_url')
        site_config = decision_data.get('site_config', {})
        site_name = decision_data.get('site_name')
        is_rescued = decision_data.get('is_rescued', False)

        pl_url = raw_urls.get('pl')
        specific_candidates_on_page = raw_urls.get('specific_poster_candidates', [])
        other_arts_on_page = raw_urls.get('arts', [])
        direct_poster_url = raw_urls.get('poster')

        final_image_sources = {
            'poster_source': None, 'poster_mode': None,
            'original_poster_source': '',
            'landscape_source': None, 'arts': [], 'temp_poster_filepath': None,
            'skip_poster_download': False, 'skip_landscape_download': False,
            'is_user_poster': False, 'is_user_landscape': False,
            'processed_from_url': None,
        }

        # imagehash 사용 조건 확인 및 ps_url 조정
        use_advanced_comparison = False
        is_imagehash_installed = False
        
        if cls.config.get('use_imagehash', False):
            try:
                import imagehash
                use_advanced_comparison = True
                is_imagehash_installed = True
            except ImportError:
                is_imagehash_installed = False
        else:
            # 설정이 꺼져 있어도 설치 여부는 확인 (로그 출력용)
            try:
                import imagehash
                is_imagehash_installed = True
            except ImportError:
                is_imagehash_installed = False

        if ps_url and not use_advanced_comparison:
            if not is_imagehash_installed:
                logger.warning("imagehash library not found. Falling back to basic poster selection.")
            else:
                logger.debug("Imagehash is disabled by user setting. Falling back to basic poster selection.")
            ps_url = None # ps_url을 비워서 비교 없는 로직을 타도록 유도

        should_process_poster = True
        should_process_landscape = True

        # 로컬 이미지 서버 모드 사전 소스 결정
        if image_mode == 'image_server':
            paths = decision_data['image_server_paths']
            rewrite = decision_data['rewrite_flag']
            url_prefix = paths.get('url_prefix')
            code_lower = ui_code.lower()

            if url_prefix:
                user_poster_filename = decision_data['user_files_exist']['poster']
                if user_poster_filename:
                    final_image_sources['poster_source'] = f"{url_prefix}/{user_poster_filename}"
                    final_image_sources['skip_poster_download'] = True
                    final_image_sources['is_user_poster'] = True
                    should_process_poster = False
                elif is_rescued and decision_data['system_files_exist']['poster']:
                    final_image_sources['poster_source'] = f"{url_prefix}/{decision_data['system_files_exist']['poster']}"
                    final_image_sources['skip_poster_download'] = True
                    should_process_poster = False
                elif decision_data['system_files_exist']['poster'] and not rewrite:
                    final_image_sources['poster_source'] = f"{url_prefix}/{decision_data['system_files_exist']['poster']}"
                    final_image_sources['skip_poster_download'] = True
                    should_process_poster = False

                user_landscape_filename = decision_data['user_files_exist']['landscape']
                if user_landscape_filename:
                    final_image_sources['landscape_source'] = f"{url_prefix}/{user_landscape_filename}"
                    final_image_sources['skip_landscape_download'] = True
                    final_image_sources['is_user_landscape'] = True
                    should_process_landscape = False
                elif is_rescued and decision_data['system_files_exist']['landscape']:
                    final_image_sources['landscape_source'] = f"{url_prefix}/{decision_data['system_files_exist']['landscape']}"
                    final_image_sources['skip_landscape_download'] = True
                    should_process_landscape = False
                elif decision_data['system_files_exist']['landscape'] and not rewrite:
                    final_image_sources['landscape_source'] = f"{url_prefix}/{decision_data['system_files_exist']['landscape']}"
                    final_image_sources['skip_landscape_download'] = True
                    should_process_landscape = False

        # 구글 드라이브 모드 사전 소스 결정
        elif image_mode == 'gdrive':
            gdrive_data = decision_data.get('gdrive_data', {})
            rewrite = decision_data['rewrite_flag']

            user_p_fid = gdrive_data.get('user_p_fid')
            if user_p_fid:
                final_image_sources['poster_source'] = MetaUtil.format_gdrive_thumbnail_url(user_p_fid)
                final_image_sources['skip_poster_download'] = True
                final_image_sources['is_user_poster'] = True
                should_process_poster = False
                logger.debug(f"[{cls.site_name}] [GDrive] 원격 유저 포스터 확정 (신규 탐색 생략): {final_image_sources['poster_source']}")
            elif not rewrite and gdrive_data.get('system_p_fid'):
                final_image_sources['poster_source'] = MetaUtil.format_gdrive_thumbnail_url(gdrive_data['system_p_fid'])
                final_image_sources['skip_poster_download'] = True
                should_process_poster = False

            user_pl_fid = gdrive_data.get('user_pl_fid')
            if user_pl_fid:
                final_image_sources['landscape_source'] = MetaUtil.format_gdrive_thumbnail_url(user_pl_fid)
                final_image_sources['skip_landscape_download'] = True
                final_image_sources['is_user_landscape'] = True
                should_process_landscape = False
                logger.debug(f"[{cls.site_name}] [GDrive] 원격 유저 랜드스케이프 확정 (신규 탐색 생략): {final_image_sources['landscape_source']}")
            elif not rewrite and gdrive_data.get('system_pl_fid'):
                final_image_sources['landscape_source'] = MetaUtil.format_gdrive_thumbnail_url(gdrive_data['system_pl_fid'])
                final_image_sources['skip_landscape_download'] = True
                should_process_landscape = False

        # 포스터 소스 결정
        is_user_poster = final_image_sources.get('is_user_poster', False)

        # 사이트 모듈에서 이미 세로 포스터나 크롭본을 직접 넘긴 경우
        if direct_poster_url:
            # Keep a selected local cache and its skip flag as one decision.
            apply_direct_poster = not is_user_poster and (
                image_mode != 'image_server' or should_process_poster
            )
            if apply_direct_poster:
                final_image_sources['poster_source'] = direct_poster_url
            image_server_prefix = str(
                decision_data.get('image_server_paths', {}).get('url_prefix') or ''
            ).rstrip('/')
            is_generated_image_url = (
                isinstance(direct_poster_url, str) and (
                    '/metadata/normal/' in direct_poster_url or
                    '_p_user.' in direct_poster_url or
                    (image_server_prefix and direct_poster_url.startswith(image_server_prefix))
                )
            )
            if direct_poster_url.startswith('http') and not is_generated_image_url:
                final_image_sources['original_poster_source'] = direct_poster_url
                if apply_direct_poster:
                    final_image_sources['poster_mode'] = None
            elif apply_direct_poster:
                final_image_sources['poster_mode'] = 'local_file'
                temp_dir = os.path.join(path_data, "tmp")
                if os.path.commonpath([temp_dir, os.path.abspath(direct_poster_url)]) == temp_dir:
                    final_image_sources['temp_poster_filepath'] = direct_poster_url

        # PS 이미지가 있거나 세로 포스터 탐색이 필요한 경우 (유저 포스터가 있어도 원본 탐색은 완주)
        elif ps_url:
            apply_ps_to_poster = False
            label_from_ui_code = ui_code.split('-', 1)[0] if '-' in ui_code else (re.match(r'([A-Z]+)', ui_code.upper()).group(1) if re.match(r'([A-Z]+)', ui_code.upper()) else '')
            if label_from_ui_code:
                if site_config.get('ps_force_labels_set') and label_from_ui_code in site_config['ps_force_labels_set']:
                    apply_ps_to_poster = True

            if apply_ps_to_poster:
                if not is_user_poster:
                    final_image_sources['poster_source'] = ps_url
                final_image_sources['original_poster_source'] = ps_url

            im_sm_obj = cls.imopen(ps_url)
            try:
                if im_sm_obj:
                    pl_height = 0
                    pl_valid = False
                    if pl_url:
                        try:
                            im_pl_obj = cls.imopen(pl_url)
                            if im_pl_obj:
                                pl_height = im_pl_obj.height
                                standard_aspect_ratio = 1.4225
                                pos = cls.has_hq_poster(im_sm_obj, im_pl_obj, aspect_ratio=standard_aspect_ratio)
                                if pos: pl_valid = True
                                im_pl_obj.close()
                        except: pass

                    # 우선 후보군(MGStage의 pf_e_ 및 DMM 포스터 등) 탐색
                    poster_candidates_simple = ([pl_url] if pl_url else []) + specific_candidates_on_page
                    for candidate_url in poster_candidates_simple:
                        im_lg_obj = None
                        try:
                            im_lg_obj = cls.imopen(candidate_url)
                            if im_lg_obj and cls.is_hq_poster(im_sm_obj, im_lg_obj):
                                if pl_valid and pl_height > im_lg_obj.height:
                                    continue
                                logger.debug(f"썸네일과 같은 이미지를 최적 포스터로 선택: {candidate_url}")
                                if not is_user_poster:
                                    final_image_sources['poster_source'] = candidate_url
                                final_image_sources['original_poster_source'] = candidate_url
                                break
                        finally:
                            if im_lg_obj: im_lg_obj.close()

                    # 확장 후보군 탐색
                    if not final_image_sources.get('original_poster_source'):
                        all_candidates_advanced = list(dict.fromkeys(([pl_url] if pl_url else []) + other_arts_on_page))
                        for candidate_url in all_candidates_advanced:
                            im_lg_obj = None
                            try:
                                im_lg_obj = cls.imopen(candidate_url)
                                if im_lg_obj and cls.is_hq_poster(im_sm_obj, im_lg_obj):
                                    if pl_valid and pl_height > im_lg_obj.height:
                                        continue
                                    logger.debug(f"고화질 포스터 선택 완료: {candidate_url}")
                                    if not is_user_poster:
                                        final_image_sources['poster_source'] = candidate_url
                                    final_image_sources['original_poster_source'] = candidate_url
                                    break
                            finally:
                                if im_lg_obj: im_lg_obj.close()

                    # 유저 포스터가 없을 때만 무거운 크롭 연산 수행
                    if not is_user_poster and not final_image_sources.get('poster_source'):
                        all_candidates_advanced = list(dict.fromkeys(([pl_url] if pl_url else []) + other_arts_on_page))
                        standard_aspect_ratio = 1.4225
                        for candidate_url in all_candidates_advanced:
                            im_lg_obj = cls.imopen(candidate_url)
                            if not im_lg_obj: continue
                            found_poster_for_this_candidate = False
                            try:
                                w, h = im_lg_obj.size
                                aspect_ratio = w / h if h > 0 else 0
                                crop_pos = None

                                if abs(aspect_ratio - (4/3)) < 0.05:
                                    processed_lg_obj = None
                                    final_poster = None
                                    try:
                                        top_crop = int(h * 0.0567)
                                        bottom_crop = h - top_crop
                                        box = (0, top_crop, w, bottom_crop)
                                        cropped_view = im_lg_obj.crop(box)
                                        processed_lg_obj = cropped_view.copy()
                                        cropped_view.close()
                                        pos = cls.has_hq_poster(im_sm_obj, processed_lg_obj, aspect_ratio=standard_aspect_ratio)
                                        if pos:
                                            final_poster = SiteUtilAv.imcrop(processed_lg_obj, position=pos, aspect_ratio=standard_aspect_ratio)
                                            if final_poster:
                                                temp_filepath = cls.save_pil_to_temp(final_poster, image_format=im_lg_obj.format)
                                                if temp_filepath:
                                                    final_image_sources['poster_source'] = temp_filepath
                                                    final_image_sources['poster_mode'] = 'local_file'
                                                    final_image_sources['temp_poster_filepath'] = temp_filepath
                                                    final_image_sources['processed_from_url'] = candidate_url
                                                    found_poster_for_this_candidate = True
                                    finally:
                                        if processed_lg_obj: processed_lg_obj.close()
                                        if final_poster: final_poster.close()

                                if not found_poster_for_this_candidate:
                                    if aspect_ratio >= 1.7:
                                        sm_w, sm_h = im_sm_obj.size
                                        sm_aspect = sm_h / sm_w if sm_w > 0 else standard_aspect_ratio
                                        with im_lg_obj.crop((w / 2, 0, w, h)) as right_half_obj:
                                            sub_pos = cls.has_hq_poster(im_sm_obj, right_half_obj, aspect_ratio=sm_aspect)
                                            if sub_pos:
                                                crop_pos = f"r_{sub_pos}_{sm_aspect:.4f}"
                                        if not crop_pos:
                                            with im_lg_obj.crop((0, 0, w / 2, h)) as left_half_obj:
                                                sub_pos = cls.has_hq_poster(im_sm_obj, left_half_obj, aspect_ratio=sm_aspect)
                                                if sub_pos:
                                                    crop_pos = f"l_{sub_pos}_{sm_aspect:.4f}"
                                        if not crop_pos:
                                            with im_sm_obj.crop((0, sm_h * 0.07, sm_w, sm_h * 0.93)) as cropped_sm_obj:
                                                sm_w_new, sm_h_new = cropped_sm_obj.size
                                                sm_aspect_new = sm_h_new / sm_w_new if sm_w_new > 0 else standard_aspect_ratio
                                                single_pos = cls.has_hq_poster(cropped_sm_obj, im_lg_obj, aspect_ratio=sm_aspect_new)
                                                if single_pos:
                                                    crop_pos = f"{single_pos}_{sm_aspect_new:.4f}"

                                    if not crop_pos:
                                        single_pos = cls.has_hq_poster(im_sm_obj, im_lg_obj, aspect_ratio=standard_aspect_ratio)
                                        if single_pos:
                                            crop_pos = f"{single_pos}_{standard_aspect_ratio:.4f}"

                                    if crop_pos:
                                        final_image_sources.update({'poster_source': candidate_url, 'poster_mode': f"crop_{crop_pos}"})
                                        found_poster_for_this_candidate = True
                            finally:
                                if im_lg_obj: im_lg_obj.close()

                            if found_poster_for_this_candidate:
                                break
            finally:
                if im_sm_obj: im_sm_obj.close()

            if not is_user_poster and not final_image_sources.get('poster_source'):
                forced_crop_mode = None
                if site_config.get('crop_mode'):
                    for line in site_config['crop_mode']:
                        parts = [x.strip() for x in line.split(":", 1)]
                        if len(parts) == 2 and parts[0].upper() == label_from_ui_code and parts[1].lower() in "rlc":
                            forced_crop_mode = parts[1].lower()
                            break
                if forced_crop_mode and pl_url:
                    final_image_sources.update({'poster_source': pl_url, 'poster_mode': f"crop_{forced_crop_mode}"})

        elif specific_candidates_on_page or (site_name == 'javdb'):
            portrait_found = False
            for candidate_url in specific_candidates_on_page:
                if cls.is_portrait_high_quality_image(cls.imopen(candidate_url)):
                    if not is_user_poster:
                        final_image_sources['poster_source'] = candidate_url
                    final_image_sources['original_poster_source'] = candidate_url
                    portrait_found = True
                    break

            if not is_user_poster and not portrait_found:
                forced_crop_mode = None
                label = ui_code.split('-', 1)[0]
                if label and site_config.get('crop_mode'):
                    for rule in site_config['crop_mode']:
                        parts = [x.strip() for x in rule.split(":", 1)]
                        if len(parts) == 2 and parts[0].upper() == label.upper() and parts[1].lower() in "rlc":
                            forced_crop_mode = parts[1].lower()
                            break
                if forced_crop_mode and pl_url:
                    final_image_sources.update({'poster_source': pl_url, 'poster_mode': f"crop_{forced_crop_mode}"})

                if not final_image_sources.get('poster_source') and pl_url:
                    try:
                        im_lg_obj = cls.imopen(pl_url)
                        w, h = im_lg_obj.size
                        aspect_ratio = w / h if h > 0 else 0
                        if abs(aspect_ratio - (4/3)) < 0.05:
                            im_no_lb = im_lg_obj.crop((0, int(h * 0.0533), w, h - int(h * 0.0533)))
                            processed_im = SiteUtilAv.imcrop(im_no_lb, position='r')
                            temp_filepath = cls.save_pil_to_temp(processed_im, image_format=im_lg_obj.format)
                            if temp_filepath:
                                final_image_sources.update({'poster_source': temp_filepath, 'poster_mode': 'local_file', 'temp_poster_filepath': temp_filepath, 'processed_from_url': pl_url})
                            processed_im.close(); im_no_lb.close()
                        elif aspect_ratio >= 1.7:
                            final_image_sources.update({'poster_source': pl_url, 'poster_mode': 'crop_r_c'})
                        elif aspect_ratio < (4/3 - 0.05):
                            final_image_sources.update({'poster_source': pl_url, 'poster_mode': 'crop_c'})
                        else:
                            final_image_sources.update({'poster_source': pl_url, 'poster_mode': 'crop_r'})
                    finally:
                        if im_lg_obj: im_lg_obj.close()

        if not is_user_poster and not final_image_sources.get('poster_source') and ps_url:
            final_image_sources['poster_source'] = ps_url

        if cls.module_char == 'E' and not final_image_sources.get('poster_source') and pl_url:
            portrait_source = cls.select_portrait_source([pl_url])
            if portrait_source:
                final_image_sources['poster_source'] = portrait_source
                final_image_sources['original_poster_source'] = portrait_source

        # 랜드스케이프 소스 결정
        if should_process_landscape:
            # logger.debug(f"Determining landscape source for {ui_code} as no user/system file exists or rewrite is on.")
            final_image_sources['landscape_source'] = pl_url

        # DMM Amateur의 최종 커버를 확정한 뒤 팬아트 제외와 개수 제한을 적용한다.
        if (site_name == 'dmm' and decision_data.get('content_type') == 'amateur'
                and final_image_sources.get('poster_source') == final_image_sources.get('landscape_source')):
            if other_arts_on_page:
                final_image_sources['landscape_source'] = other_arts_on_page[0]
                final_image_sources['skip_landscape_download'] = False
                logger.debug("[ImageUtil] DMM Amateur: P and PL are identical. Replaced landscape with first sample image.")

        # 팬아트는 원본 목록의 복사본에서만 선택한다.
        if image_mode != 'image_server' or decision_data['rewrite_flag']:
            final_thumb_source_urls = set()
            if final_image_sources.get('landscape_source'):
                final_thumb_source_urls.add(final_image_sources['landscape_source'])
            if final_image_sources.get('original_poster_source'):
                final_thumb_source_urls.add(final_image_sources['original_poster_source'])

            poster_source = final_image_sources.get('poster_source')
            if poster_source:
                if final_image_sources.get('poster_mode') == 'local_file':
                    processed_from = final_image_sources.get('processed_from_url')
                    if processed_from: final_thumb_source_urls.add(processed_from)
                elif isinstance(poster_source, str) and poster_source.startswith('http'):
                    final_thumb_source_urls.add(poster_source)

            all_potential_arts = list(dict.fromkeys(other_arts_on_page))

            final_fanarts = []
            exclude_set = set(final_thumb_source_urls)
            for art_url in all_potential_arts:
                if art_url and art_url not in exclude_set:
                    final_fanarts.append(art_url)

            max_arts = site_config.get('max_arts', 0)
            final_image_sources['arts'] = final_fanarts[:max_arts] if max_arts > 0 else []

        return final_image_sources


    @classmethod
    def image_output(cls, source, image_format=None):
        """Validate bytes, then return the actual encoded bytes/format/extension/MIME."""
        raw = source if isinstance(source, bytes) else None
        image = Image.open(BytesIO(raw)) if raw is not None else source
        try:
            image.load()
            detected = image.format or image.info.get('_source_format') or image_format or 'PNG'
            if detected not in ('JPEG', 'PNG', 'WEBP', 'GIF'):
                raise ValueError('미지원 이미지 형식: ' + str(detected))
            original = cls.config.get('image_save_mode', 'jpeg').lower() in ('original', 'source', 'raw')
            fmt = detected if original else 'JPEG'
            if raw is not None and original:
                payload = raw
            else:
                converted = None
                try:
                    if fmt == 'JPEG' and (image.mode not in ('RGB', 'L') or 'transparency' in image.info):
                        rgba = image.convert('RGBA')
                        converted = Image.new('RGB', rgba.size, (255, 255, 255))
                        converted.paste(rgba, mask=rgba.getchannel('A'))
                        rgba.close()
                    elif fmt == 'GIF' and image.mode not in ('P', 'L'):
                        # A transformed RGBA frame cannot retain arbitrary GIF alpha.
                        fmt = 'PNG'
                    with BytesIO() as out:
                        (converted or image).save(out, format=fmt, **({'quality': 95} if fmt in ('JPEG', 'WEBP') else {}))
                        payload = out.getvalue()
                finally:
                    if converted is not None: converted.close()
            # Verify the final representation, including encoder-selected modes.
            with Image.open(BytesIO(payload)) as check:
                check.load()
                fmt = check.format
            ext = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp', 'GIF': 'gif'}[fmt]
            return payload, fmt, ext, Image.MIME[fmt]
        finally:
            if raw is not None: image.close()

    @classmethod
    def save_pil_to_temp(cls, pil_obj, image_format=None):
        try:
            payload, _, extension, _ = cls.image_output(pil_obj, image_format=image_format)
            temp_dir = os.path.join(path_data, 'tmp')
            os.makedirs(temp_dir, exist_ok=True)
            fd, filepath = tempfile.mkstemp(prefix='temp_poster_', suffix='.' + extension, dir=temp_dir)
            with os.fdopen(fd, 'wb') as fp: fp.write(payload)
            return filepath
        except Exception:
            logger.exception('[ImageUtil] 파생 포스터 인코딩 실패')
            return None


    @classmethod
    def proxy_image_reference(cls, source):
        params = {'site': cls.site_name, 'url': source}
        return f"{F.SystemModelSetting.get('ddns')}/metadata/normal/jav_image?{urlencode(params)}"

    @classmethod
    def finalize_images_for_entity(cls, entity, decision_data):
        try:
            return cls._finalize_images_for_entity(entity, decision_data)
        except Exception as exc:
            from metadata.util_runtime import redact_diagnostic, storage_logger
            cls.set_image_storage_state(entity, 'failed', str(redact_diagnostic(exc)), mode=decision_data.get('image_mode'))
            storage_logger(logger).exception('[ImageUtil] [%s/%s] 이미지 처리 실패, 기존 자산 보존', cls.module_char, entity.code)
        finally:
            cls.record_completed_image_assets(entity, decision_data)
            from metadata.util_metadata import MetaUtil
            MetaUtil.settle_image_replacements(entity, decision_data)

    @classmethod
    def check_new_poster_placeholder(cls, entity, source):
        """Inspect a newly staged JAV_CEN poster, never a reused storage asset."""
        if cls.module_char != 'C':
            return False
        with Image.open(source if isinstance(source, str) else BytesIO(source)) as image:
            placeholder = cls.is_placeholder_image(image)
        results = entity.extra_info.setdefault('_image_results', [])
        result = next((r for r in results if r.get('media_type') == 'poster'), None)
        if result is None:
            result = dict(media_type='poster', sort_order=0, status='source_missing', stage='source')
            results.append(result)
        result.update(placeholder=placeholder)
        if placeholder:
            result.update(status='source_invalid', stage='source', reason='사이트 플레이스홀더 포스터')
            logger.info('[%s] 새 포스터 플레이스홀더 감지, 저장 생략: %s', cls.site_name, entity.code)
        return placeholder

    @classmethod
    def _finalize_stored_images(cls, entity, decision):
        """Encode before staging; both stores use the same per-slot result contract."""
        from metadata.util_metadata import MetaUtil
        from metadata.util_preview import MediaReplacement
        from metadata.util_runtime import redact_diagnostic, storage_logger
        mode = decision['image_mode']
        remote = decision.get('gdrive_data') or {}
        local = decision.get('image_server_paths') or {}
        sources = decision.get('final_image_sources') or {}
        category = 'WESTERN' if cls.module_char == 'W' else 'JAV_UNCEN' if cls.module_char == 'E' else 'JAV_CEN'
        stem = str(entity.ui_code or entity.code or '').lower()
        if not stem or stem in ('.', '..') or any(char in stem for char in ('/', '\\', ':', '\x00', '\n', '\r')):
            raise ValueError('이미지 저장 파일명이 유효한 작품 코드가 아닙니다.')
        entries = decision.setdefault('_media_replacements', [])
        entity.extra_info['_media_replacements'] = entries
        results = entity.extra_info['_image_results'] = []
        paths = decision.setdefault('_stored_image_paths', {})
        files = remote.get('remote_files') or {}
        for name, fid in files.items():
            if fid:
                paths[str(fid)] = '/'.join(filter(None, (remote.get('rel_dir'),
                    getattr(files, 'actual_names', {}).get(str(fid), name))))
        queued, queued_slots = {}, {}
        temporary = os.path.join(path_data, 'tmp')
        os.makedirs(temporary, exist_ok=True)

        def attach(kind, index, url):
            if kind == 'fanart':
                # Keep ordering even when a preceding fanart failed.
                art_urls[index] = url
            else:
                entity.thumb.append(EntityThumb(aspect=kind, value=url))
                entity.extra_info['poster_url' if kind == 'poster' else 'landscape_url'] = url

        art_urls = {}
        slots = [('landscape', 1, 'pl', sources.get('landscape_source'), None),
                 ('poster', 0, 'p', sources.get('poster_source'), sources.get('poster_mode'))]
        # Reject a bad source before any slot from this JAV_CEN attempt is published.
        if category == 'JAV_CEN':
            slots.reverse()
        slots += [('fanart', i, 'art_' + str(i + 1), source, None)
                  for i, source in enumerate(sources.get('arts') or [])]
        if mode == 'gdrive':
            initial = MetaUtil.image_initial_observation((remote.get('rel_dir', '') + '/_').strip('/'), category,
                decision.setdefault('_image_observations', {}), remote.get('remote_files'))
            existing_names = [row['Name'] for row in initial['files']]
        else:
            folder = local.get('target_folder')
            existing_names = os.listdir(folder) if folder and os.path.isdir(folder) else []
        art_pattern = re.compile(re.escape(stem) + r'_art_([1-9]\d*)(?:_user)?\.(?:jpe?g|png|webp|gif)$', re.I)
        extra_indices = {int(match.group(1)) - 1 for name in existing_names if (match := art_pattern.fullmatch(name))}
        slots += [('fanart', i, 'art_' + str(i + 1), None, None) for i in sorted(extra_indices) if i >= len(sources.get('arts') or [])]
        with tempfile.TemporaryDirectory(prefix='image_outputs_', dir=temporary) as work:
            for kind, index, suffix, source, source_mode in slots:
                result = dict(media_type=kind, sort_order=index, status='source_missing', stage='source')
                results.append(result)
                stage = 'lookup'
                entry = None
                try:
                    user = (remote.get('user_' + suffix + '_fid') if mode == 'gdrive' else
                            (decision.get('user_files_exist') or {}).get(kind))
                    user_name = None
                    user_names = [stem + '_' + suffix + '_user.' + ext for ext in ('jpg', 'jpeg', 'png', 'webp', 'gif')]
                    if mode == 'gdrive':
                        initial = MetaUtil.image_initial_observation((remote.get('rel_dir', '') + '/_').strip('/'), category,
                            decision.setdefault('_image_observations', {}), remote.get('remote_files'))
                        user_rows = [row for row in initial['files'] if row['Name'].casefold() in user_names]
                        if len(user_rows) > 1:
                            raise ValueError('사용자 이미지 후보가 복수여서 변경을 보류합니다.')
                        if user_rows:
                            user = user_rows[0]['ID']
                            paths[str(user)] = '/'.join(filter(None, (remote.get('rel_dir'), user_rows[0]['Name'])))
                    if kind == 'fanart' or not user:
                        user_name = next((name for name in user_names if files.get(name)), None) if mode == 'gdrive' else next(
                            (name for name in user_names if os.path.isfile(os.path.join(local.get('target_folder') or '', name))), None)
                        if user_name: user = files[user_name] if mode == 'gdrive' else user_name
                    if user:
                        url = MetaUtil.format_gdrive_thumbnail_url(user) if mode == 'gdrive' else local['url_prefix'].rstrip('/') + '/' + user
                        attach(kind, index, url)
                        result.update(status='reused', stage='complete', user=True)
                        continue
                    candidates = MetaUtil.image_slot_candidates(entity, decision, kind, index)
                    if len(candidates) > 1:
                        raise ValueError('동일 이미지 슬롯의 후보가 복수여서 변경/재사용을 보류합니다.')
                    selected_cache = False
                    if len(candidates) == 1 and sources.get('skip_' + kind + '_download'):
                        selected_cache = (MetaUtil._item_drive_id(source) == candidates[0].get('ID') if mode == 'gdrive' else
                            source == local['url_prefix'].rstrip('/') + '/' + candidates[0]['Name'])
                    shared = False
                    if candidates and decision.get('rewrite_flag', True) and not selected_cache:
                        candidate = candidates[0]
                        shared = MetaUtil._manual_image_references(dict(category=category,
                            storage='gdrive' if mode == 'gdrive' else 'local', automatic_reuse=True,
                            old=dict(url=MetaUtil.format_gdrive_thumbnail_url(candidate.get('ID')) if mode == 'gdrive' else
                                     local['url_prefix'].rstrip('/') + '/' + candidate['Name'],
                                     fid=candidate.get('ID') if mode == 'gdrive' else '',
                                     relative_path=candidate['relative_path'],
                                     owner_code=(decision.get('refresh_owner') or {}).get('code') or entity.code)))
                    if candidates and (not decision.get('rewrite_flag', True) or selected_cache or shared):
                        candidate = candidates[0]
                        relative = candidate['relative_path']
                        # Read-only reuse needs no mutation receipt or DB write authority.
                        if mode == 'image_server':
                            if MetaUtil._manual_file_stat(candidate['target']) != candidate['stat']:
                                raise ValueError('기존 로컬 이미지가 변경되어 재사용을 보류합니다.')
                            with Image.open(candidate['target']) as image:
                                image.load()
                                if image.format not in ('JPEG', 'PNG', 'WEBP', 'GIF'):
                                    raise ValueError('미지원 이미지 형식: ' + str(image.format))
                            url = local['url_prefix'].rstrip('/') + '/' + candidate['Name']
                        else:
                            from metadata.util_preview import MetaPreviewUtil
                            MetaPreviewUtil.validate_remote_media(candidate)
                            url = MetaUtil.format_gdrive_thumbnail_url(candidate['ID'])
                        attach(kind, index, url)
                        result.update(status='reused', stage='complete', relative_path=relative)
                        continue
                    if not source:
                        continue
                    stage = 'download'
                    if os.path.isfile(str(source)):
                        with open(source, 'rb') as fp: raw = fp.read()
                    else:
                        response = cls.jav_image(url=source, mode=source_mode, site=cls.site_name)
                        if response is None or response.status_code != 200:
                            raise ValueError('이미지 다운로드 실패')
                        raw = response.data
                    stage = 'decode/encode'
                    payload, fmt, ext, _ = cls.image_output(raw)
                    name = stem + '_' + suffix + '.' + ext
                    staged = os.path.join(work, name)
                    with open(staged, 'wb') as fp: fp.write(payload)
                    if kind == 'poster' and cls.check_new_poster_placeholder(entity, staged):
                        cls.set_image_storage_state(entity, 'complete', mode=mode)
                        return
                    relative = ('/'.join(filter(None, (remote.get('rel_dir'), name))) if mode == 'gdrive' else
                        os.path.relpath(os.path.join(local['target_folder'], name),
                            MetaUtil.image_local_root()).replace(os.sep, '/'))
                    result.update(format=fmt, relative_path=relative)
                    stage = 'stage'
                    entry = MetaUtil.prepare_final_image_replacement(entity, decision, relative, kind, index)
                    stage = 'upload' if mode == 'gdrive' else 'publish'
                    if mode == 'gdrive':
                        queued[relative] = staged
                        queued_slots[relative] = (kind, index, result, entry)
                    else:
                        cls.publish_image_file(staged, entry['target'], replacement=entry)
                        attach(kind, index, local['url_prefix'].rstrip('/') + '/' + name)
                        result.update(status='saved', stage='complete')
                except Exception as exc:
                    if result.get('relative_path'):
                        result['attempted_relative_path'] = result.pop('relative_path')
                    if result.get('format'):
                        result['attempted_format'] = result.pop('format')
                    result.update(status='failed', stage=stage, reason=str(redact_diagnostic(exc)))
                    storage_logger(logger).exception('[ImageUtil] [%s/%s/%s:%s] %s 실패; 기존 자산 보존',
                        category, entity.code, kind, index, stage)
                    if entry:
                        result['cleanup_pending'] = bool(MetaUtil.finish_media_replacements([entry], False))
            if queued:
                try:
                    uploaded = MetaUtil.upload_images_to_gdrive(queued, category=category,
                        overwrite=decision.get('rewrite_flag', True), replacements=entries, code=entity.code)
                except Exception:
                    storage_logger(logger).exception('[ImageUtil] [%s/%s] 이미지 일괄 업로드 실패', category, entity.code)
                    uploaded = {}
                for relative, (kind, index, result, entry) in queued_slots.items():
                    fid = uploaded.get(relative)
                    if fid:
                        paths[str(fid)] = relative
                        attach(kind, index, MetaUtil.format_gdrive_thumbnail_url(fid))
                        result.update(status='saved', stage='complete')
                    else:
                        result['attempted_relative_path'] = result.pop('relative_path', relative)
                        if result.get('format'): result['attempted_format'] = result.pop('format')
                        result.update(status='failed', stage='upload/registration', reason='업로드 또는 File ID 확인 실패')
                        storage_logger(logger).warning('[ImageUtil] [%s/%s/%s:%s] 업로드/등록 실패; 기존 자산 보존', category, entity.code, kind, index)
                        result['cleanup_pending'] = bool(MetaUtil.finish_media_replacements([entry], False))
            entity.fanart.extend(art_urls.get(i, '') for i in range(max(art_urls, default=-1) + 1))
        if category == 'JAV_CEN':
            entity.thumb.sort(key=lambda thumb: 0 if thumb.aspect == 'landscape' else 1)
            results.sort(key=lambda result: {'landscape': 0, 'poster': 1}.get(result['media_type'], 2))
        failed = [r for r in results if r['status'] == 'failed']
        cls.set_image_storage_state(entity, 'failed' if failed else 'complete',
            '; '.join(r['media_type'] + ': ' + r.get('reason', '') for r in failed), mode=mode)

    @classmethod
    def _finalize_images_for_entity(cls, entity, decision_data):
        from metadata.util_metadata import MetaUtil
        if entity.thumb is None: entity.thumb = []
        if entity.fanart is None: entity.fanart = []

        image_mode = decision_data['image_mode']
        cls.set_image_storage_state(entity, 'pending', mode=image_mode)
        image_sources = decision_data['final_image_sources']
        raw_image_urls = decision_data.get('raw_urls', {})

        poster_source = image_sources.get('poster_source')
        poster_mode = image_sources.get('poster_mode', '')
        landscape_source = image_sources.get('landscape_source')
        arts = image_sources.get('arts', [])

        if image_mode in ('image_server', 'gdrive'):
            return cls._finalize_stored_images(entity, decision_data)

        if not image_sources or (not poster_source and not landscape_source and not arts):
            expected = any(raw_image_urls.get(key) for key in ('ps', 'poster', 'pl', 'merge_covers'))
            cls.set_image_storage_state(entity, 'failed' if expected else 'complete',
                                        '이미지 원본을 최종 저장 대상으로 결정하지 못했습니다.' if expected else '')
            return

        initial_thumb_count = len(entity.thumb)
        initial_fanart_count = len(entity.fanart)

        # 안전하게 jav_image 호출 헬퍼
        def safe_jav_image(url, mode=None, site=None):
            from werkzeug.exceptions import HTTPException
            try:
                if url and os.path.isfile(url):
                    with open(url, 'rb') as fp:
                        return Response(fp.read(), mimetype='image/jpeg')
                return cls.jav_image(url=url, mode=mode, site=site)
            except HTTPException as e:
                logger.debug(f"Image processing failed (HTTP {e.code}) for {url}")
                return None
            except Exception as e:
                logger.error(f"Image processing error for {url}: {e}")
                return None

        if image_mode == 'ff_proxy':
            # Storage-free mode keeps site URLs; URL proxying belongs to output copies.
            original = getattr(entity, 'original', None) or {}
            raw_thumb = original.get('thumb') or {}
            if poster_source and os.path.isfile(str(poster_source)):
                poster_source = raw_thumb.get('poster')
            if landscape_source and os.path.isfile(str(landscape_source)):
                landscape_source = raw_thumb.get('landscape')
            if poster_source:
                entity.thumb.append(EntityThumb(aspect="poster", value=poster_source))
            if landscape_source:
                entity.thumb.append(EntityThumb(aspect="landscape", value=landscape_source))
            entity.fanart.extend(arts)

        elif image_mode == 'discord_proxy':
            def apply(url, use_proxy_server, server_url):
                if not use_proxy_server:
                    return url
                if url and '/attachments/' in url:
                    return server_url.rstrip('/') + '/attachments/' + url.split('/attachments/')[1]
                return url

            use_proxy_server = cls.MetadataSetting.get('jav_censored_use_discord_proxy_server') == 'True'
            server_url = cls.MetadataSetting.get('jav_censored_discord_proxy_server_url')
            use_my_webhook = cls.MetadataSetting.get('jav_censored_use_my_webhook') == 'True'
            webhook_list = cls.MetadataSetting.get_list('jav_censored_my_webhook_list')
            webhook_url = None

            # --- 포스터 처리 ---
            response_bytes = None
            if poster_mode == 'local_file':
                try:
                    with open(poster_source, 'rb') as f:
                        response_bytes = BytesIO(f.read())
                except Exception as e:
                    logger.error(f"이미지 중계용 로컬 파일 읽기 실패: {e}")
            else:
                response = safe_jav_image(url=poster_source, mode=poster_mode, site=cls.site_name)
                if response is not None and response.status_code == 200: response_bytes = BytesIO(response.data)

            if response_bytes:
                if (not image_sources.get('is_user_poster') and not image_sources.get('skip_poster_download')
                        and cls.check_new_poster_placeholder(entity, poster_source if poster_mode == 'local_file' else response_bytes.getvalue())):
                    cls.set_image_storage_state(entity, 'complete', mode=image_mode)
                    return
                if use_my_webhook and webhook_list:
                    webhook_url = webhook_list[random.randint(0, len(webhook_list) - 1)]
                discord_url = SupportDiscord.discord_proxy_image_bytes(response_bytes, webhook_url=webhook_url)
                final_url = apply(discord_url, use_proxy_server, server_url)
                entity.thumb.append(EntityThumb(aspect="poster", value=final_url))
                if final_url and cls.module_char == 'C':
                    for result in entity.extra_info.get('_image_results') or []:
                        if result.get('media_type') == 'poster' and result.get('placeholder') is False:
                            result.update(status='saved', stage='complete')

            # --- 랜드스케이프 처리 ---
            if landscape_source:
                response = safe_jav_image(url=landscape_source, site=cls.site_name)
                if response is not None and response.status_code == 200:
                    response_bytes = BytesIO(response.data)
                    if use_my_webhook and webhook_list:
                        webhook_url = webhook_list[random.randint(0, len(webhook_list) - 1)]
                    discord_url = SupportDiscord.discord_proxy_image_bytes(response_bytes, webhook_url=webhook_url)
                    final_url = apply(discord_url, use_proxy_server, server_url)
                    entity.thumb.append(EntityThumb(aspect="landscape", value=final_url))

            # --- 팬아트 처리 ---
            for art_url in arts:
                response = safe_jav_image(url=art_url, site=cls.site_name)
                if response is not None and response.status_code == 200:
                    response_bytes = BytesIO(response.data)
                    if use_my_webhook and webhook_list:
                        webhook_url = webhook_list[random.randint(0, len(webhook_list) - 1)]
                    discord_url = SupportDiscord.discord_proxy_image_bytes(response_bytes, webhook_url=webhook_url)
                    final_url = apply(discord_url, use_proxy_server, server_url)
                    entity.fanart.append(final_url)

        assets = [(getattr(t, 'aspect', None), getattr(t, 'value', None), 0) for t in entity.thumb or []]
        assets += [('fanart', url, idx) for idx, url in enumerate(entity.fanart or [])]
        observations = cls.record_completed_image_assets(entity, decision_data)

        unique_thumb_urls = {t.value if hasattr(t, 'value') else t.get('value') for t in (entity.thumb or []) if (hasattr(t, 'value') and t.value) or (isinstance(t, dict) and t.get('value'))}
        unique_fanarts = {f for f in (entity.fanart or []) if f}
        new_thumbs = entity.thumb[initial_thumb_count:]
        produced_kinds = {getattr(t, 'aspect', None) or (t.get('aspect') if isinstance(t, dict) else '') for t in new_thumbs
                          if (getattr(t, 'value', None) or (t.get('value') if isinstance(t, dict) else ''))}
        missing_poster = bool(poster_source or raw_image_urls.get('ps') or raw_image_urls.get('poster')) and 'poster' not in produced_kinds
        missing_landscape = bool(landscape_source or raw_image_urls.get('pl') or raw_image_urls.get('merge_covers')) and 'landscape' not in produced_kinds
        produced_arts = [url for url in entity.fanart[initial_fanart_count:] if url]
        if missing_poster or missing_landscape or len(produced_arts) < len(arts):
            cls.set_image_storage_state(entity, 'failed', '요청한 이미지의 다운로드 또는 저장이 완료되지 않았습니다.')
            return
        if image_mode == 'gdrive':
            observed = {(asset['media_type'], asset['url']) for asset in observations
                        if asset.get('gdrive_fileid') and asset.get('relative_path')}
            required = [('landscape' if kind == 'landscape' else 'fanart' if kind == 'fanart' else 'poster', url)
                        for kind, url, _ in assets if url]
            if any(asset not in observed for asset in required):
                cls.set_image_storage_state(entity, 'failed', '이미지 File ID 또는 저장 상대 경로가 확인되지 않았습니다.')
                return
        elif image_mode == 'image_server':
            from urllib.parse import unquote, urlsplit
            for _, url, _ in assets:
                prefix = str(server_url_prefix or '').rstrip('/') + '/'
                if not str(url).startswith(prefix):
                    cls.set_image_storage_state(entity, 'failed', '로컬 이미지 저장 경로를 확인할 수 없습니다.')
                    return
                filename = unquote(urlsplit(str(url)[len(prefix):]).path)
                filepath = os.path.join(target_folder, filename)
                if not os.path.isfile(filepath) or os.path.getsize(filepath) == 0:
                    cls.set_image_storage_state(entity, 'failed', '로컬 이미지 파일이 없거나 비어 있습니다.')
                    return
        cls.set_image_storage_state(entity, 'complete')
        logger.info(f"[ImageUtil] 이미지 처리 완료: 대표·가로 이미지 {len(unique_thumb_urls)}개 확인 ({'팬아트 '+str(len(unique_fanarts))+'개' if unique_fanarts else '팬아트 없음'})")


    # endregion 이미지 처리 관련
    ################################################


    ################################################
    # region SiteUtilAV 이미지 처리 관련
    @classmethod
    def is_portrait_high_quality_image(cls, img_pil_object, min_height=600, aspect_ratio_threshold=1.2):
        """주어진 PIL Image 객체가 세로형 고화질 이미지인지 판단합니다."""
        if not img_pil_object: return False
        try:
            width, height = img_pil_object.size
            if width == 0: return False
            return height >= min_height and (height / width) >= aspect_ratio_threshold
        except Exception: return False


    @classmethod
    def select_portrait_source(cls, candidates):
        """Accept a native poster candidate only when the received image is portrait."""
        for source in dict.fromkeys(url for url in candidates if url):
            image = cls.imopen(source)
            if image is None:
                continue
            try:
                if image.height > image.width:
                    return source
            finally:
                image.close()
        return None

    @classmethod
    def is_hq_poster(cls, im_sm_obj, im_lg_obj):
        """두 PIL Image 객체의 시각적 유사성을 판단합니다."""
        try:
            from imagehash import dhash as hfun, phash
        except ImportError:
            return False

        try:
            if im_sm_obj is None or im_lg_obj is None: return False

            ws, hs = im_sm_obj.size; wl, hl = im_lg_obj.size
            if hs == 0 or hl == 0: return False
            if abs((ws / hs) - (wl / hl)) > 0.1: return False

            hdis_d = hfun(im_sm_obj) - hfun(im_lg_obj)
            if hdis_d >= 10: return False
            if hdis_d <= 5: return True

            hdis_p = phash(im_sm_obj) - phash(im_lg_obj)
            threshold = cls.config.get('hq_poster_threshold_strict')
            return (hdis_d + hdis_p) < threshold
        except Exception: return False


    @classmethod
    def has_hq_poster(cls, im_sm_obj, im_lg_obj, aspect_ratio):
        """두 PIL Image 객체를 받아 크롭 영역 일치 여부를 판단하고 크롭 위치를 반환합니다."""
        try:
            from imagehash import phash, average_hash
        except ImportError:
            return None

        try:
            if im_sm_obj is None or im_lg_obj is None: return None

            ws, hs = im_sm_obj.size; wl, hl = im_lg_obj.size
            if ws > wl or hs > hl: return None

            positions = ["c", "r", "l"]
            threshold = cls.config.get('hq_poster_threshold_normal')

            for pos in positions:
                cropped_im = None
                try:
                    cropped_im = SiteUtilAv.imcrop(im_lg_obj, position=pos, aspect_ratio=aspect_ratio)
                    if cropped_im is None: continue

                    # average_hash와 phash를 조합하여 비교
                    dist_a = average_hash(im_sm_obj) - average_hash(cropped_im)
                    dist_p = phash(im_sm_obj) - phash(cropped_im)

                    if (dist_a + dist_p) < threshold:
                        return pos
                finally:
                    # 원본 객체가 아닌 새로 생성된 크롭 이미지일 때만 안전하게 닫기
                    if cropped_im and cropped_im is not im_lg_obj:
                        cropped_im.close()
            return None
        except Exception as e:
            logger.debug(f"has_hq_poster exception: {e}")
            return None


    # endregion SiteUtilAV 이미지 처리 관련
    ################################################


    ################################################
    # region 유틸


    @classmethod
    def _parse_ui_code(cls, cid_part_raw: str, content_type: str = 'unknown', category: str = None) -> tuple:
        special_rules = []
        generic_rules = []

        # 카테고리 또는 호출 모듈 특성에 따른 파싱 규칙 분기
        target_mod = None
        if category:
            cat_upper = str(category).upper()
            if cat_upper in ['JAV_UNCEN', 'UNCENSORED']:
                target_mod = 'uncensored'
            elif cat_upper in ['JAV_CEN', 'CENSORED']:
                target_mod = 'censored'
        elif getattr(cls, 'module_char', None) == 'E':
            target_mod = 'uncensored'
        elif getattr(cls, 'module_char', None) == 'C':
            target_mod = 'censored'

        parsing_rules = cls._yaml_settings.get('jav_parsing_rules', {}) if isinstance(cls._yaml_settings, dict) else {}
        generic_rules = (cls.config.get('generic_parser_rules') if cls.config else None) or parsing_rules.get('generic_rules', []) or []

        if target_mod == 'uncensored':
            special_rules = (cls.config.get('uncensored_parser_rules') if cls.config else None) or parsing_rules.get('uncensored_special_rules', []) or []
        elif target_mod == 'censored':
            special_rules = (cls.config.get('censored_parser_rules') if cls.config else None) or parsing_rules.get('censored_special_rules', []) or []
        else:
            censored_rules = (cls.config.get('censored_parser_rules') if cls.config else None) or parsing_rules.get('censored_special_rules', []) or []
            uncensored_rules = (cls.config.get('uncensored_parser_rules') if cls.config else None) or parsing_rules.get('uncensored_special_rules', []) or []
            special_rules = censored_rules + uncensored_rules

        all_rules = special_rules + generic_rules

        if not all_rules:
            logger.warning("UI Code Parser rules not loaded in config.")
            ui_code = cid_part_raw.upper()
            label_part = ui_code.split('-')[0].lower() if '-' in ui_code else ui_code.lower()
            return ui_code, label_part, ""

        # CID 전처리
        processed_cid = unicodedata.normalize('NFKC', str(cid_part_raw or '')).lower().strip()
        processed_cid = re.sub(r'^[hn]_\d', '', processed_cid)
        processed_cid = re.sub(r'\.\w+$', '', processed_cid)
        processed_cid = re.sub(r'[\[\(].*?[\]\)]', '', processed_cid).strip()
        suffix_strip_match = re.match(r'^(.*\d+)([a-z]+)$', processed_cid, re.I)
        if suffix_strip_match:
            processed_cid = suffix_strip_match.group(1)

        final_label_part, final_num_part, final_search_label_part, rule_applied = "", "", "", False

        for line in all_rules:
            line = line.strip()
            if not line or line.startswith('#'):
                continue

            parts = line.split('=>')
            if len(parts) != 2:
                logger.warning(f"Invalid rule format (expected 'pattern => template'): {line}")
                continue

            pattern, template = parts[0].strip(), parts[1].strip()

            try:
                match = re.match(pattern, processed_cid, re.I)
                if match:
                    template_parts = template.split('|')
                    if len(template_parts) < 2:
                        continue

                    label_template = template_parts[0]
                    num_template = template_parts[1]
                    search_label_template = template_parts[2] if len(template_parts) > 2 else None

                    groups = match.groups()
                    groups = tuple('' if g is None else g for g in groups)
                    final_label_part = label_template.format(*groups)
                    final_num_part = num_template.format(*groups)

                    if search_label_template:
                        final_search_label_part = search_label_template.format(*groups)

                    rule_applied = True
                    break
            except (re.error, IndexError) as e:
                logger.error(f"규칙 적용 실패: '{line}' - {e}")

        # 모든 규칙에 실패했을 경우의 폴백
        if not rule_applied:
            logger.debug(f"UI Code Parser: No rule matched for '{processed_cid}'. Falling back.")
            match_fallback = re.match(r'^([0-9a-z]+)-(\d+)$', processed_cid, re.I)
            if match_fallback:
                final_label_part = match_fallback.group(1)
                final_num_part = match_fallback.group(2)
                logger.debug(f"UI Code Parser Fallback: Hyphen split successful -> Label:'{final_label_part}', Num:'{final_num_part}'")
            else:
                final_label_part, final_num_part = processed_cid, ""

        label_ui_part = final_label_part.upper().strip('-_ ')

        if final_num_part.isdigit():
            num_stripped = final_num_part.lstrip('0') or "0"
            num_ui_part = num_stripped.zfill(3)
        else:
            num_ui_part = final_num_part.upper().strip('-_ ')

        if label_ui_part and num_ui_part:
            ui_code_final = f"{label_ui_part}-{num_ui_part}"
        else:
            ui_code_final = label_ui_part or cid_part_raw.upper()

        score_label_part = final_search_label_part.lower() if final_search_label_part else final_label_part.lower()
        score_num_raw_part = final_num_part

        return ui_code_final, score_label_part, score_num_raw_part


    @classmethod
    def _parse_ui_code_uncensored(cls, cid_part_raw: str) -> str:
        """
        Uncensored 품번을 파싱하고 표준화된 UI 코드를 반환합니다.
        (예: 'fc2-ppv-1234567' -> 'FC2-1234567')
        """
        ui_code_final, _, _ = cls._parse_ui_code(cid_part_raw, category='JAV_UNCEN')
        return ui_code_final


    @classmethod
    def _is_actor_in_db(cls, actor_name):
        """배우명이 로컬 인물 DB(meta_person) 또는 배포 DB(jav_actors)에 이미 등록되어 매칭 가능한지 확인"""
        if not actor_name or not isinstance(actor_name, str):
            return False
        clean_name = actor_name.strip()
        if not clean_name or clean_name in ['素人', '----', 'なし', '不明', '素人さん', '一般人']:
            return False

        try:
            from .site_avdbs import SiteAvdbs
            # 통합 인물 DB(meta_person) 선행 확인
            if SiteAvdbs._search_from_meta_person_db([clean_name]):
                return True
            # 로컬 배포 DB(jav_actors_*.db) 확인
            if SiteAvdbs._search_from_local_db([clean_name]):
                return True
        except Exception as e:
            logger.debug(f"[{cls.site_name}] 배우 DB 존재 여부 확인 예외: {e}")
        return False


    @classmethod
    def shiroutoname_info(cls, entity):
        """upgrade entity(meta info) by shiroutoname"""
        if not entity or not getattr(entity, 'originaltitle', None):
            return entity

        # 배우 정보가 존재하고 이미 DB에 등록된 유효 배우인 경우 불필요한 원격 조회 생략
        actors = getattr(entity, 'actor', None) or []
        if actors:
            has_db_matched_actor = False
            for act in actors:
                act_name = getattr(act, 'name_org', '') or (act.get('name_org', '') if isinstance(act, dict) else '')
                if not act_name:
                    act_name = getattr(act, 'name', '') or (act.get('name', '') if isinstance(act, dict) else '')
                if cls._is_actor_in_db(act_name):
                    has_db_matched_actor = True
                    break

            if has_db_matched_actor:
                # logger.debug(f"[{cls.site_name}] 이미 DB 매칭된 배우가 존재하므로 Shiroutoname 조회를 생략합니다: {entity.originaltitle}")
                return entity

        target_code = entity.originaltitle.lower().strip()
        data = None
        for d in cls.__shiroutoname_info(entity.originaltitle):
            d_code = (d.get("code") or "").lower().strip()
            if target_code in d_code or d_code in target_code:
                data = d
                break
        if data is None:
            return entity
        if data.get("premiered", None):
            value = data["premiered"].replace("/", "-")
            entity.premiered = value
            entity.year = int(value[:4])
        if data.get("actors", []):
            entity.actor = [EntityActor(name_org=a["name"]) for a in data["actors"]]
            logger.debug(f"[{cls.site_name}] Shiroutoname 배우 정보 보정 완료: {entity.originaltitle} -> {[a.name_org for a in entity.actor]}")
        return entity


    @classmethod
    def __shiroutoname_info(cls, keyword):
        url = "https://shiroutoname.com/"
        tree = None
        max_retries = 2
        timeout_sec = 10

        # 최신 브라우저 기본 헤더(User-Agent 등)를 바탕으로 shiroutoname 전용 헤더 구성
        shirouto_headers = cls.get_base_default_headers()
        shirouto_headers['Referer'] = 'https://shiroutoname.com/'
        shirouto_headers['Accept'] = 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8'
        shirouto_headers['Accept-Language'] = 'ja,ko-KR;q=0.9,ko;q=0.8,en-US;q=0.7,en;q=0.6'
        shirouto_headers.pop('cookie', None)
        shirouto_headers.pop('Cookie', None)

        # 워드프레스 검색 쿼리 지연을 고려하여 10초 타임아웃 및 재시도 수행
        for attempt in range(max_retries):
            try:
                tree = cls.get_tree(url, params={"s": keyword}, headers=shirouto_headers, timeout=timeout_sec)
                if tree is not None:
                    break
                logger.debug(f"[{cls.site_name}] Shiroutoname 응답 없음, 재시도 ({attempt + 1}/{max_retries}): {keyword}")
                time.sleep(1)
            except Exception as e_req:
                logger.debug(f"[{cls.site_name}] Shiroutoname 요청 예외 ({attempt + 1}/{max_retries}): {e_req}")
                time.sleep(1)

        if tree is None:
            logger.debug(f"[{cls.site_name}] Shiroutoname 접속 불가로 조회 건너뜀 (Timeout or No Response): {keyword}")
            return []

        # 검색 결과 0건 감지 시 즉시 조기 반환 (Fast-Exit)
        is_empty_result = bool(
            tree.xpath('//div[contains(@class, "none")]') or
            tree.xpath('//h1[contains(text(), "結果0件")]') or
            tree.xpath('//p[contains(@class, "none")]')
        )
        if is_empty_result:
            logger.debug(f"[{cls.site_name}] Shiroutoname 검색 결과 0건 확인 (조기 종료): {keyword}")
            return []

        results = []
        try:
            articles = tree.xpath("//section//article")
            if not articles:
                articles = tree.xpath("//article")

            for article in articles:
                # 품번(code) 추출 (product 영역의 텍스트 우선 탐색)
                code_val = ""
                code_nodes = article.xpath('.//div[contains(@class, "product-title-name")]//text()')
                if code_nodes:
                    code_val = "".join(code_nodes).strip()
                if not code_val:
                    alt_code_nodes = article.xpath('.//div[contains(text(), "品番")]/following-sibling::div//text()')
                    if alt_code_nodes:
                        code_val = "".join(alt_code_nodes).strip()

                # 출연 배우(actors) 추출 (mlink, flink 구분 없이 실제 배우명 수집 및 중복 제거)
                actors = []
                seen_actor_names = set()
                actress_links = article.xpath('.//div[contains(@class, "actress-name")]//a | .//a[contains(@class, "mlink") or contains(@class, "flink")]')
                for a_tag in actress_links:
                    act_name = a_tag.text_content().strip()
                    act_name = re.sub(r'\s+', ' ', act_name).strip()
                    if act_name and act_name not in seen_actor_names:
                        seen_actor_names.add(act_name)
                        actors.append({
                            "name": act_name,
                            "href": a_tag.attrib.get('href', '')
                        })

                # 출시일(premiered) 추출
                premiered_val = ""
                prem_nodes = article.xpath('.//div[contains(text(), "配信日")]/following-sibling::div//text()')
                if prem_nodes:
                    premiered_val = "".join(prem_nodes).strip()

                # 아마추어 소인명(name) 추출
                ama_name = ""
                ama_nodes = article.xpath('.//div[contains(text(), "素人名")]/following-sibling::div//text()')
                if ama_nodes:
                    ama_name = "".join(ama_nodes).strip()

                # 시리즈(series) 추출
                series_val = ""
                series_nodes = article.xpath('.//div[contains(text(), "シリーズ")]/following-sibling::div//text()')
                if series_nodes:
                    series_val = "".join(series_nodes).strip()

                # 제목(title) 및 이미지(thumb_url) 안전 추출
                h2_nodes = article.xpath('.//h2')
                raw_title = h2_nodes[0].text_content().strip() if h2_nodes else ""
                img_nodes = article.xpath('.//img')
                thumb_url = ""
                if img_nodes:
                    thumb_url = img_nodes[0].attrib.get('data-src') or img_nodes[0].attrib.get('src') or ""

                link_nodes = article.xpath('.//a/@href')
                article_link = link_nodes[0] if link_nodes else ""

                if code_val or actors:
                    results.append({
                        "title": raw_title,
                        "code": code_val,
                        "name": ama_name,
                        "premiered": premiered_val,
                        "series": series_val,
                        "link": article_link,
                        "thumb_url": thumb_url,
                        "actors": actors
                    })

            if results:
                logger.debug(f"[{cls.site_name}] Shiroutoname 검색 성공: {keyword} -> {len(results)}건 발견")

        except Exception as e_parse:
            logger.debug(f"[{cls.site_name}] Shiroutoname parsing error: {e_parse}")

        return results


    @classmethod
    def clean_and_split_tags(cls, raw_tag_text: str) -> list:
        """
        전각/반각 공백, 일본식 쉼표(，, 、), 가운뎃점(・), 슬래시(/), 해시태그(#) 등으로 뭉쳐진
        복합 태그 문자열을 개별 단어 리스트로 정제하여 분리합니다.
        """
        if not raw_tag_text or not isinstance(raw_tag_text, str):
            return []

        # 1. 해시태그(#) 및 불필요한 따옴표/괄호 정리
        text = re.sub(r'[#\"\'\[\]\(\)]', ' ', raw_tag_text)

        # 2. 모든 구분자(전각/반각 공백, 전각/반각 쉼표, 일본식 모점, 가운뎃점, 슬래시)를 단일 구분자로 치환
        # \u3000(전각 공백), \uFF0C(전각 쉼표), \u3001(일본식 쉼표 、), \u30FB(가운뎃점 ・)
        delimiters = r'[\s\u3000,\uFF0C\u3001\u30FB/\\]+'
        tokens = [t.strip() for t in re.split(delimiters, text) if t.strip()]

        # 2자 미만의 무의미한 특수문자나 숫자 단독 찌꺼기 제외
        clean_tokens = []
        for t in tokens:
            if t and t not in clean_tokens:
                clean_tokens.append(t)
        return clean_tokens


    @classmethod
    def get_translated_tag(cls, *args):
        """사용자 지정 JSON -> 표준 AV 사전 -> 자동 번역 캐시 -> 실시간 번역."""
        if not args:
            return ""
        tag = args[-1]
        if not tag or not isinstance(tag, str):
            return tag

        from ..av_tag_store import (
            normalize_tag_text, canonical_tag_name, lookup_user_tag,
            lookup_standard_tag, lookup_cached_tag, store_cached_tag,
            translation_is_usable,
        )
        tag = normalize_tag_text(tag)
        if not tag:
            return tag

        # User overrides (including an intentional empty value) always win.
        translated = lookup_user_tag(path_data, tag)
        if translated is not None:
            return translated
        translated = lookup_standard_tag(tag)
        if translated is not None:
            return translated
        if SiteUtilAv.is_include_hangul(tag):
            return tag
        translated = lookup_cached_tag(path_data, tag)
        if translated is not None:
            return translated

        # Auto detection also handles Chinese genre names from JAVDB/JavBus.
        source_lang = 'en' if tag.isascii() and re.search('[A-Za-z]', tag) else 'auto'
        translated = cls.trans(tag, source=source_lang, target='ko')
        if isinstance(translated, str):
            translated = re.sub(r'\s+', '', translated)
        if not translation_is_usable(tag, translated):
            logger.debug('[AV Tags] 번역 캐시 미등록: %s', tag)
            return canonical_tag_name(tag)
        return store_cached_tag(path_data, tag, translated, source_lang) or translated


    @classmethod
    def _calculate_score(cls, original_keyword, item_ui_code):
        """
        모든 사이트에서 사용하는 표준 점수 계산기.
        """
        try:
            # [1단계: 표준화] 키워드를 표준 UI Code로 변환
            kw_ui_code, _, _ = cls._parse_ui_code(original_keyword)
            # item_ui_code는 이미 표준화된 상태로 전달됨

            # [2단계: 분할] UI Code를 '레이블 파트'와 '넘버 파트'로 분할
            kw_label_part, kw_num_part = (kw_ui_code.split('-', 1) + [''])[:2] if '-' in kw_ui_code else (kw_ui_code, '')
            item_label_part, item_num_part = (item_ui_code.split('-', 1) + [''])[:2] if '-' in item_ui_code else (item_ui_code, '')

            # --- 넘버 파트 정규화 (숫자로만 구성된 경우에만 적용) ---
            # 'G02'는 그대로, '003'은 '3'으로 변환
            if kw_num_part.isdigit(): kw_num_part = kw_num_part.lstrip('0') or '0'
            if item_num_part.isdigit(): item_num_part = item_num_part.lstrip('0') or '0'
            
            # --- [3단계: 비교 및 점수 부여] ---
            # 최우선 조건: 넘버 파트가 정확히 일치해야 함
            if kw_num_part == item_num_part and kw_num_part != '':
                # 넘버가 일치하므로 레이블 파트를 분석
                
                # 레이블 파트에서 (숫자 접두사, 문자 레이블) 분해
                kw_match = re.match(r'^(\d+)([A-Z].*)$', kw_label_part)
                item_match = re.match(r'^(\d+)([A-Z].*)$', item_label_part)

                kw_prefix, kw_label = (kw_match.group(1), kw_match.group(2)) if kw_match else ('', kw_label_part)
                item_prefix, item_label = (item_match.group(1), item_match.group(2)) if item_match else ('', item_label_part)
                
                # 레이블의 '문자' 부분이 정확히 일치하는지 확인
                if kw_label == item_label:
                    if kw_prefix == item_prefix:
                        return 100 # 모든 게 정확히 일치
                    elif (kw_prefix and not item_prefix) or (not kw_prefix and item_prefix):
                        return 99 # 한쪽에만 숫자 접두사
                    elif kw_prefix != item_prefix:
                        return 80 # 둘 다 있지만 불일치
                else:
                    return 60 # 넘버는 같지만 문자 레이블이 다름
            else:
                return 60 # 넘버 파트가 다름
        except Exception as e:
            logger.error(f"작품 일치도 계산 실패: 검색어 {original_keyword}, 결과 품번 {item_ui_code} — {e}")
            return 20


    @classmethod
    def A_P(cls, text: str) -> str:
        """
        HTML 태그를 정제하고 기본적인 텍스트를 정리하는 유틸리티 메서드.
        (A_P는 Anti-Parsing의 약자)
        """
        if not text:
            return ""

        try:
            import html

            # macOS 자모 분리(NFD) 및 유니코드 깨짐 방지를 위한 NFC 정규화
            text = unicodedata.normalize('NFC', str(text))

            # <br> 태그를 줄바꿈(\n)으로 변환
            text = re.sub(r'<\s*br\s*/?\s*>', '\n', text, flags=re.I)

            # 스크립트와 스타일 태그 삭제
            text = re.sub(r'<\s*script[^>]*>.*?<\s*/\s*script\s*>', '', text, flags=re.I | re.DOTALL)
            text = re.sub(r'<\s*style[^>]*>.*?<\s*/\s*style\s*>', '', text, flags=re.I | re.DOTALL)

            # HTML 엔티티 변환
            text = html.unescape(text)

            # 커스텀 태그 및 표준 태그 제거
            text = re.sub(r'</?\s*FC2_VideoPlayer[^>]*>', '', text, flags=re.I)
            text = re.sub(r'</?\s*fc2-video-player[^>]*>', '', text, flags=re.I)
            text = re.sub(r'</?[a-zA-Z]+[1-6]?(?:>|\s[^>]*>)', '', text)

            text = html.unescape(text)
            text = re.sub(r'(\s*\n\s*){3,}', '\n\n', text).strip()

            return text
        except Exception as e:
            logger.debug(f"A_P parsing error: {e}")
            return text


    @staticmethod
    def parse_image_file_mode(value):
        mode = str(value if value is not None else '').strip() or '0644'
        if not re.fullmatch(r'0?[0-7]{3}', mode):
            raise ValueError('이미지 파일 권한은 0644, 0664 같은 3~4자리 8진수로 입력하세요.')
        return int(mode, 8)

    @classmethod
    def local_image_file_mode(cls, parent):
        setting = cls.MetadataSetting
        if setting is None:
            # Storage-only batches may run before the first site's set_config().
            try:
                from metadata.setup import P as MetadataPlugin
                setting = MetadataPlugin.ModelSetting
            except ImportError:
                pass
        config = cls.config or {}
        root = ((setting.get('jav_censored_image_server_local_path') if setting is not None else None)
                or config.get('image_server_local_path') or os.path.join(path_data, 'images'))
        if os.path.commonpath((os.path.realpath(parent), os.path.realpath(root))) != os.path.realpath(root):
            return None
        value = (setting.get('jav_censored_image_server_file_mode') if setting is not None
                 else config.get('image_server_file_mode'))
        return cls.parse_image_file_mode(value)

    @classmethod
    def publish_image_file(cls, source, destination, replacement=None):
        if replacement is not None:
            from metadata.util_preview import MediaReplacement
            if not replacement.get('image_contract') or os.path.abspath(destination) != os.path.abspath(replacement['target']):
                raise ValueError('이미지 게시 영수증의 대상이 일치하지 않습니다.')
            MediaReplacement.image_write_start(replacement, source)
        parent = os.path.dirname(os.path.abspath(destination))
        mode = cls.local_image_file_mode(parent)
        if replacement is not None and mode is None:
            mode = 0o644
        os.makedirs(parent, exist_ok=True)
        backup = None
        written = False
        if replacement is None and os.path.lexists(destination):
            import uuid
            backup = str(destination) + '.old_' + uuid.uuid4().hex
            os.rename(destination, backup)
        try:
            with open(source, 'rb') as src:
                fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                written = True
                with os.fdopen(fd, 'wb') as dst:
                    shutil.copyfileobj(src, dst)
            if mode is not None:
                os.chmod(destination, mode)
            if replacement is not None:
                MediaReplacement.generated(replacement)
        except Exception:
            if written and os.path.exists(destination):
                os.remove(destination)
            if backup:
                os.rename(backup, destination)
            raise
        if backup:
            os.remove(backup)

    @classmethod
    def save_image_bytes(cls, data, destination):
        tmp_dir = os.path.join(path_data, 'tmp')
        os.makedirs(tmp_dir, exist_ok=True)
        fd, staging = tempfile.mkstemp(prefix='image_', suffix='.tmp', dir=tmp_dir)
        try:
            with os.fdopen(fd, 'wb') as fp:
                fp.write(data)
            cls.publish_image_file(staging, destination)
        finally:
            if os.path.exists(staging): os.remove(staging)

    @classmethod
    def _save_image_data(cls, image_data_bytesio: BytesIO, save_path: str, replacement=None) -> bool:
        tmp_dir = os.path.join(path_data, 'tmp')
        os.makedirs(tmp_dir, exist_ok=True)
        fd, staging = tempfile.mkstemp(prefix='image_', suffix='.img', dir=tmp_dir)
        os.close(fd)
        try:
            if not cls._encode_image_data(image_data_bytesio, staging):
                return False
            cls.publish_image_file(staging, save_path, replacement=replacement)
            return True
        finally:
            if os.path.exists(staging): os.remove(staging)

    @classmethod
    def _encode_image_data(cls, image_data_bytesio: BytesIO, save_path: str) -> bool:
        try:
            image_data_bytesio.seek(0)
            payload, _, _, _ = cls.image_output(image_data_bytesio.read())
            with open(save_path, 'wb') as fp: fp.write(payload)
            return True
        except Exception:
            logger.exception('[ImageUtil] 이미지 검증/인코딩 실패')
            return False


    @classmethod
    def actor_storage_relative_path(cls, actor, domain='JAV', image_mode=None):
        from metadata.mod_meta_db import ModuleMetaDb
        domain = str(domain).upper()
        def value(key):
            return actor.get(key, '') if isinstance(actor, dict) else getattr(actor, key, '')
        mode = image_mode or cls.MetadataSetting.get('western_actor_image_mode' if domain == 'WESTERN' else 'jav_censored_actor_image_mode')
        media = ModuleMetaDb.person_media(actor) if hasattr(actor, 'person_idx') else ModuleMetaDb.normalize_person_media(value('media_src'), domain=domain)
        recorded = media['official'].get('remote_img_path' if mode == 'gdrive' else 'cached_local_img_path')
        if recorded:
            recorded = recorded.replace('\\', '/')
            if recorded.startswith('/') or ':' in recorded or '..' in recorded.split('/'):
                raise ValueError('Invalid recorded actor cache path')
            return recorded
        actor_id = value('person_idx') or value('actor_idx')
        if domain == 'WESTERN':
            name = value('name_en') or value('name_org') or value('name_ko')
            clean = lambda text: re.sub(r'[^\w\s가-힣-]', '', str(text).strip()).replace(' ', '_')
            stem = clean(name)
            if actor_id:
                stem += '_' + clean(actor_id)
            folder = cls._get_actor_folder_name_western(name)
            root = cls.MetadataSetting.get('western_image_server_actor_path') or '/western/actors'
        else:
            clean = lambda text: re.sub(r'\s+', '_', str(text).strip())
            ko, org = value('name_ko'), value('name_org')
            stem = clean(ko) or clean(org)
            if org and clean(org) != clean(ko):
                stem += '_(' + clean(org) + ')'
            if actor_id:
                stem += '_' + clean(actor_id)
            folder = cls._get_actor_folder_name((ko or org or '#')[0])
            root = cls.MetadataSetting.get('jav_censored_image_server_actor_path') or '/jav/actors'
        return '/'.join((root.strip('/\\'), folder, stem + '.jpg'))

    @classmethod
    def save_actor_image(cls, entity_actor, skip_existing=None):
        try:
            from metadata.mod_meta_db import ModuleMetaDb
            if ModuleMetaDb.sync_registered_actor_image(entity_actor, 'JAV', skip_existing):
                return
            return cls._save_actor_image(entity_actor, skip_existing=skip_existing)
        except Exception as exc:
            cls.set_image_storage_state(entity_actor, 'failed', str(exc))
            logger.warning('[ImageUtil] 인물 이미지 처리 실패, 인물 정보는 유지: %s', exc, exc_info=True)

    @classmethod
    def _save_actor_image(cls, entity_actor, skip_existing=None):
        """
        배우 이미지를 로컬에 저장하고 entity_actor.thumb를 업데이트합니다.
        """
        # 정보 추출 (객체/딕셔너리 호환)
        thumb_url = None
        kor_name = ""
        jpn_name = ""
        actor_idx = ""

        if isinstance(entity_actor, dict):
            thumb_url = entity_actor.get('thumb')
            kor_name = entity_actor.get('name_ko', '')
            jpn_name = entity_actor.get('name_org', '')
            actor_idx = entity_actor.get('actor_idx', '')
        else:
            thumb_url = getattr(entity_actor, 'site_img_url', None) or getattr(entity_actor, 'thumb', None) or getattr(entity_actor, 'thumb_url', None)
            kor_name = getattr(entity_actor, 'name_ko', '')
            jpn_name = getattr(entity_actor, 'name_org', '')
            actor_idx = getattr(entity_actor, 'actor_idx', '') or getattr(entity_actor, 'person_idx', '')

        if not thumb_url or not actor_idx: return

        actor_img_mode = cls.MetadataSetting.get('jav_censored_actor_image_mode') or 'gds'
        if actor_img_mode in ('gdrive', 'image_server'):
            cls.set_image_storage_state(entity_actor, 'pending', mode=actor_img_mode)
        rewrite = cls.MetadataSetting.get_bool('jav_censored_image_server_rewrite') if skip_existing is None else not skip_existing

        # URL 파싱 (프록시 URL인 경우 원본 추출)
        real_thumb_url = thumb_url
        if 'jav_image' in thumb_url and 'url=' in thumb_url:
            try:
                from urllib.parse import parse_qs, urlparse
                parsed = urlparse(thumb_url)
                qs_dict = parse_qs(parsed.query)
                if 'url' in qs_dict:
                    real_thumb_url = qs_dict['url'][0]
            except Exception as e:
                logger.error(f"이미지 프록시 주소 분석 실패: {e}")

        def clean_name(n):
            return re.sub(r'\s+', '_', str(n).strip())

        name_part = clean_name(kor_name) or clean_name(jpn_name)
        if jpn_name and clean_name(jpn_name) != clean_name(kor_name):
            name_part += f"_({clean_name(jpn_name)})"

        clean_actor_idx = clean_name(actor_idx)
        filename_base = f"{name_part}_{clean_actor_idx}.jpg" if clean_actor_idx else f"{name_part}.jpg"

        first_char = kor_name[0] if kor_name else (jpn_name[0] if jpn_name else '#')
        sub_folder = cls._get_actor_folder_name(first_char)
        pure_sub_rel = f"{sub_folder}/{filename_base}"
        actor_sub_path = (cls.MetadataSetting.get('jav_censored_image_server_actor_path') or '/jav/actors').strip('/\\')
        relative_path = f"{actor_sub_path}/{pure_sub_rel}".lstrip('/')
        relative_path = cls.actor_storage_relative_path(entity_actor, 'JAV', actor_img_mode)

        final_thumb_url = ""
        user_gid = ""

        # 구글 드라이브 모드: 로컬 폴더를 건너뛰고 원격 사전 검사 후 tmp 업로드
        if actor_img_mode == 'gdrive':
            from metadata.util_preview import MetaPreviewUtil
            from metadata.util_metadata import MetaUtil

            if not rewrite:
                existing_fid = MetaPreviewUtil.get_remote_file_id(relative_path, category='JAV_CEN', is_image=True)
                if existing_fid:
                    final_thumb_url = MetaUtil.format_gdrive_thumbnail_url(existing_fid)
                    user_gid = existing_fid
                    logger.debug(f"[{cls.site_name}] [GDrive] 배우 사진 원격 확인 ➔ 다운로드 스킵: {existing_fid}")

            if not final_thumb_url:
                tmp_dir = os.path.join(path_data, 'tmp')
                os.makedirs(tmp_dir, exist_ok=True)
                image_fd, tmp_file = tempfile.mkstemp(prefix='gdrive_image_', suffix='.jpg', dir=tmp_dir)
                os.close(image_fd)
                try:
                    res = cls.get_response(real_thumb_url, timeout=15)
                    if res and res.status_code == 200:
                        if not cls._save_image_data(BytesIO(res.content), tmp_file):
                            with open(tmp_file, 'wb') as f: f.write(res.content)
                        user_gid = MetaUtil.upload_image_to_gdrive(tmp_file, relative_path, category='JAV_CEN', overwrite=rewrite, prechecked=not rewrite) or ''
                        if user_gid:
                            final_thumb_url = MetaUtil.format_gdrive_thumbnail_url(user_gid)
                finally:
                    if os.path.exists(tmp_file):
                        try: os.remove(tmp_file)
                        except Exception: pass

        # 로컬 이미지 서버 모드: 로컬 디스크에만 저장
        elif actor_img_mode == 'image_server':
            root_path = cls.MetadataSetting.get('jav_censored_image_server_local_path')
            server_url = (cls.MetadataSetting.get('jav_censored_image_server_url') or f"{F.SystemModelSetting.get('ddns')}/images").rstrip('/')
            if not root_path or not server_url: return

            full_path = os.path.join(root_path, relative_path.replace('/', os.path.sep))
            if rewrite or not os.path.exists(full_path):
                try:
                    os.makedirs(os.path.dirname(full_path), exist_ok=True)
                    res = cls.get_response(real_thumb_url, timeout=15)
                    if not res or res.status_code != 200 or not cls._save_image_data(BytesIO(res.content), full_path):
                        cls.set_image_storage_state(entity_actor, 'failed', '인물 이미지 다운로드 또는 로컬 저장 실패')
                        return
                except Exception as e:
                    logger.error(f"인물 이미지 저장 실패: {e}")
                    return

            if not os.path.isfile(full_path) or os.path.getsize(full_path) == 0:
                cls.set_image_storage_state(entity_actor, 'failed', '인물 이미지 파일이 없거나 비어 있습니다.')
                return
            final_thumb_url = f"{server_url}/{relative_path}"

        else:
            return

        if not final_thumb_url: return

        from metadata.mod_meta_db import ModuleMetaDb
        existing_media = entity_actor.get('media_src') if isinstance(entity_actor, dict) else (ModuleMetaDb.person_media(entity_actor) if hasattr(entity_actor, 'person_idx') else getattr(entity_actor, 'media_src', {}))
        if actor_img_mode == 'gdrive' and user_gid:
            relative_path = MetaPreviewUtil.get_recorded_remote_path(user_gid, relative_path, category='JAV_CEN', is_image=True)
        media_payload = ModuleMetaDb.normalize_person_media(existing_media, domain='JAV')
        media_payload['official'].update({
            'site_img_url': real_thumb_url,
            ('remote_img_path' if actor_img_mode == 'gdrive' else 'cached_local_img_path'): relative_path,
            'site_img_urls': [real_thumb_url] if real_thumb_url else [],
        })
        if user_gid:
            media_payload['official']['official_cached_google_fileid'] = user_gid

        final_thumb_url = ModuleMetaDb.resolve_actor_thumb_url(media_payload, domain='JAV') or final_thumb_url
        if isinstance(entity_actor, dict):
            entity_actor['thumb'] = final_thumb_url
            entity_actor['media_src'] = media_payload
            if not entity_actor.get('extra_info'): entity_actor['extra_info'] = {}
            entity_actor['extra_info'].setdefault('source_data', {}).update({
                'site_img_url': real_thumb_url,
                ('remote_img_path' if actor_img_mode == 'gdrive' else 'cached_local_img_path'): relative_path,
            })
        else:
            entity_actor.thumb = final_thumb_url
            entity_actor.media_src = media_payload
            if hasattr(entity_actor, 'person_idx') and hasattr(entity_actor, 'domain'):
                ModuleMetaDb.sync_person_media_columns(entity_actor)
            entity_actor.thumb_url = final_thumb_url
            entity_actor.has_photo = True
            if not hasattr(entity_actor, 'extra_info') or not entity_actor.extra_info:
                entity_actor.extra_info = {}
            if not hasattr(entity_actor, 'person_idx'):
                entity_actor.extra_info.setdefault('source_data', {}).update({
                    'site_img_url': real_thumb_url,
                    ('remote_img_path' if actor_img_mode == 'gdrive' else 'cached_local_img_path'): relative_path,
                })

        cls.set_image_storage_state(entity_actor, 'complete')


    @staticmethod
    def _get_actor_folder_name_western(char):
        """서양 배우 첫 글자 폴더명 반환 (# 또는 A-Z)"""
        if not char:
            return "#"
        first_char = str(char).strip()[0].upper()
        if 'A' <= first_char <= 'Z':
            return first_char
        return "#"

    @classmethod
    def save_western_actor_image(cls, entity_actor, skip_existing=None):
        try:
            from metadata.mod_meta_db import ModuleMetaDb
            if ModuleMetaDb.sync_registered_actor_image(entity_actor, 'WESTERN', skip_existing):
                return
            return cls._save_western_actor_image(entity_actor, skip_existing=skip_existing)
        except Exception as exc:
            cls.set_image_storage_state(entity_actor, 'failed', str(exc))
            logger.warning('[ImageUtil] 인물 이미지 처리 실패, 인물 정보는 유지: %s', exc, exc_info=True)

    @classmethod
    def _save_western_actor_image(cls, entity_actor, skip_existing=None):
        """서양 배우 프로필 이미지를 이미지 서버 경로(#/A-Z)에 무손실 저장 ({Name}_{actor_idx}.jpg)"""
        thumb_url = None
        actor_name = ""
        actor_idx = ""

        if isinstance(entity_actor, dict):
            thumb_url = entity_actor.get('thumb')
            actor_name = entity_actor.get('name_org') or entity_actor.get('name_en', '')
            actor_idx = entity_actor.get('actor_idx', '')
        else:
            thumb_url = getattr(entity_actor, 'site_img_url', None) or getattr(entity_actor, 'thumb', None) or getattr(entity_actor, 'thumb_url', None)
            actor_name = getattr(entity_actor, 'name_org', '') or getattr(entity_actor, 'name_en', '')
            actor_idx = getattr(entity_actor, 'actor_idx', '') or getattr(entity_actor, 'person_idx', '')

        if not thumb_url or not actor_name:
            return

        actor_img_mode = cls.MetadataSetting.get('western_actor_image_mode') or 'site'
        if actor_img_mode in ('gdrive', 'image_server'):
            cls.set_image_storage_state(entity_actor, 'pending', mode=actor_img_mode)
        rewrite = cls.MetadataSetting.get_bool('jav_censored_image_server_rewrite') if skip_existing is None else not skip_existing

        real_thumb_url = thumb_url
        if 'jav_image' in thumb_url and 'url=' in thumb_url:
            try:
                from urllib.parse import parse_qs, urlparse
                parsed = urlparse(thumb_url)
                qs_dict = parse_qs(parsed.query)
                if 'url' in qs_dict:
                    real_thumb_url = qs_dict['url'][0]
            except Exception:
                pass

        def clean_name(n):
            return re.sub(r'[^\w\s가-힣-]', '', str(n).strip()).replace(' ', '_')

        clean_base_name = clean_name(actor_name)
        if not clean_base_name:
            return

        clean_idx = clean_name(actor_idx)
        filename_base = f"{clean_base_name}_{clean_idx}" if clean_idx else clean_base_name
        filename = f"{filename_base}.jpg"

        sub_folder = cls._get_actor_folder_name_western(actor_name)
        pure_sub_rel = f"{sub_folder}/{filename}"
        actor_sub_path = (cls.MetadataSetting.get('western_image_server_actor_path') or '/western/actors').strip('/\\')
        relative_path = f"{actor_sub_path}/{pure_sub_rel}".lstrip('/')
        relative_path = cls.actor_storage_relative_path(entity_actor, 'WESTERN', actor_img_mode)

        final_thumb_url = ""
        user_gid = ""

        # 구글 드라이브 모드: 원격 사전 검사 및 임시 업로드
        if actor_img_mode == 'gdrive':
            from metadata.util_preview import MetaPreviewUtil
            from metadata.util_metadata import MetaUtil

            if not rewrite:
                existing_fid = MetaPreviewUtil.get_remote_file_id(relative_path, category='WESTERN', is_image=True)
                if existing_fid:
                    final_thumb_url = MetaUtil.format_gdrive_thumbnail_url(existing_fid)
                    user_gid = existing_fid
                    logger.debug(f"[{cls.site_name}] [GDrive] 서양 배우 원격 사진 확인 ➔ 다운로드 스킵: {existing_fid}")

            if not final_thumb_url:
                tmp_dir = os.path.join(path_data, 'tmp')
                os.makedirs(tmp_dir, exist_ok=True)
                image_fd, tmp_file = tempfile.mkstemp(prefix='gdrive_image_', suffix='.jpg', dir=tmp_dir)
                os.close(image_fd)
                try:
                    res = cls.get_response(real_thumb_url, timeout=15)
                    if res and res.status_code == 200:
                        if not cls._save_image_data(BytesIO(res.content), tmp_file):
                            with open(tmp_file, 'wb') as f: f.write(res.content)
                        user_gid = MetaUtil.upload_image_to_gdrive(tmp_file, relative_path, category='WESTERN', overwrite=rewrite, prechecked=not rewrite) or ''
                        if user_gid:
                            final_thumb_url = MetaUtil.format_gdrive_thumbnail_url(user_gid)
                finally:
                    if os.path.exists(tmp_file):
                        try: os.remove(tmp_file)
                        except Exception: pass

        # 로컬 이미지 서버 모드
        elif actor_img_mode == 'image_server':
            root_path = (
                cls.MetadataSetting.get('jav_censored_image_server_local_path') or
                "/data/images"
            )
            server_url = (
                cls.MetadataSetting.get('jav_censored_image_server_url') or
                f"{F.SystemModelSetting.get('ddns')}/images"
            ).rstrip('/')
            if not root_path or not server_url: return

            full_path = os.path.join(root_path, relative_path.replace('/', os.path.sep))
            if rewrite or not os.path.exists(full_path):
                try:
                    os.makedirs(os.path.dirname(full_path), exist_ok=True)
                    res = cls.get_response(real_thumb_url, timeout=15)
                    if not res or res.status_code != 200 or not cls._save_image_data(BytesIO(res.content), full_path):
                        cls.set_image_storage_state(entity_actor, 'failed', '인물 이미지 다운로드 또는 로컬 저장 실패')
                        return
                except Exception as e:
                    logger.debug(f"[Western] 배우 이미지 다운로드 실패 ({actor_name}): {e}")
                    return

            if not os.path.isfile(full_path) or os.path.getsize(full_path) == 0:
                cls.set_image_storage_state(entity_actor, 'failed', '인물 이미지 파일이 없거나 비어 있습니다.')
                return
            final_thumb_url = f"{server_url}/{relative_path}"

        else:
            return

        if not final_thumb_url: return

        from metadata.mod_meta_db import ModuleMetaDb
        existing_media = entity_actor.get('media_src') if isinstance(entity_actor, dict) else (ModuleMetaDb.person_media(entity_actor) if hasattr(entity_actor, 'person_idx') else getattr(entity_actor, 'media_src', {}))
        if actor_img_mode == 'gdrive' and user_gid:
            relative_path = MetaPreviewUtil.get_recorded_remote_path(user_gid, relative_path, category='WESTERN', is_image=True)
        media_payload = ModuleMetaDb.normalize_person_media(existing_media, domain='WESTERN')
        # 기존 다중 사진 목록 보존 및 로컬 주소 오염 방지
        existing_photos = list(media_payload['official'].get('site_img_urls') or (entity_actor.get('photo_urls') if isinstance(entity_actor, dict) else []) or [])
        if real_thumb_url and not ModuleMetaDb.is_local_server_url(real_thumb_url) and real_thumb_url not in existing_photos:
            existing_photos.insert(0, real_thumb_url)

        saved_site_url = media_payload['official'].get('site_img_url') or ''
        if not saved_site_url or ModuleMetaDb.is_local_server_url(saved_site_url):
            if real_thumb_url and not ModuleMetaDb.is_local_server_url(real_thumb_url):
                saved_site_url = real_thumb_url
            elif existing_photos:
                saved_site_url = existing_photos[0]

        media_payload['official'].update({
            'site_img_url': saved_site_url,
            ('remote_img_path' if actor_img_mode == 'gdrive' else 'cached_local_img_path'): relative_path,
            'site_img_urls': existing_photos,
        })

        if user_gid:
            media_payload['official']['official_cached_google_fileid'] = user_gid

        final_thumb_url = ModuleMetaDb.resolve_actor_thumb_url(media_payload, domain='WESTERN') or final_thumb_url
        if isinstance(entity_actor, dict):
            entity_actor['thumb'] = final_thumb_url
            entity_actor['media_src'] = media_payload
            if not entity_actor.get('extra_info'):
                entity_actor['extra_info'] = {}
            entity_actor['extra_info'].setdefault('source_data', {}).update({
                'site_img_url': real_thumb_url,
                ('remote_img_path' if actor_img_mode == 'gdrive' else 'cached_local_img_path'): relative_path,
            })
        else:
            entity_actor.thumb = final_thumb_url
            entity_actor.media_src = media_payload
            if hasattr(entity_actor, 'person_idx') and hasattr(entity_actor, 'domain'):
                ModuleMetaDb.sync_person_media_columns(entity_actor)
            entity_actor.thumb_url = final_thumb_url
            entity_actor.has_photo = True
            if not hasattr(entity_actor, 'extra_info') or not entity_actor.extra_info:
                entity_actor.extra_info = {}
            if not hasattr(entity_actor, 'person_idx'):
                entity_actor.extra_info.setdefault('source_data', {}).update({
                    'site_img_url': real_thumb_url,
                    ('remote_img_path' if actor_img_mode == 'gdrive' else 'cached_local_img_path'): relative_path,
                })

        cls.set_image_storage_state(entity_actor, 'complete')


    @staticmethod
    def _get_actor_folder_name(char):
        """한글 초성 또는 알파벳에 따라 폴더명을 반환합니다."""
        if '가' <= char <= '힣':
            char_code = ord(char) - ord('가')
            cho_index = char_code // 588
            
            # 초성 인덱스: 0(ㄱ), 1(ㄲ), 2(ㄴ), 3(ㄷ), 4(ㄸ), 5(ㄹ), 6(ㅁ), 7(ㅂ), 8(ㅃ), 9(ㅅ), 
            #             10(ㅆ), 11(ㅇ), 12(ㅈ), 13(ㅉ), 14(ㅊ), 15(ㅋ), 16(ㅌ), 17(ㅍ), 18(ㅎ)
            
            # 폴더명 매핑 (된소리는 예사소리 폴더로, ㅋㅌㅍㅎ은 그대로)
            mapping = {
                0: '가', 1: '가',  # ㄱ, ㄲ -> 가
                2: '나',          # ㄴ -> 나
                3: '다', 4: '다',  # ㄷ, ㄸ -> 다
                5: '라',          # ㄹ -> 라
                6: '마',          # ㅁ -> 마
                7: '바', 8: '바',  # ㅂ, ㅃ -> 바
                9: '사', 10: '사', # ㅅ, ㅆ -> 사
                11: '아',         # ㅇ -> 아
                12: '자', 13: '자', # ㅈ, ㅉ -> 자
                14: '차',         # ㅊ -> 차
                15: '카',         # ㅋ -> 카
                16: '타',         # ㅌ -> 타
                17: '파',         # ㅍ -> 파
                18: '하'          # ㅎ -> 하
            }
            return mapping.get(cho_index, '기타')
            
        elif 'A' <= char.upper() <= 'Z':
            return "AZ"
        elif '0' <= char <= '9':
            return "#"
        else:
            return "#"


    @classmethod
    def is_placeholder_image(cls, target_pil_obj):
        """
        주어진 이미지가 DMM 등의 'Now Printing' 같은 가짜 플레이스홀더 이미지인지 판별합니다.
        support_site/files/now_printing.jpg와 해시를 비교합니다.
        """
        try:
            import imagehash
        except ImportError:
            return False

        if not target_pil_obj:
            return False

        try:
            placeholder_dir = os.path.join(PLUGIN_ROOT, 'files', 'placeholders')
            
            # 폴더가 없으면 생성 (최초 1회)
            if not os.path.exists(placeholder_dir):
                os.makedirs(placeholder_dir, exist_ok=True)
                # logger.debug(f"[{cls.site_name}] Placeholder directory created at {placeholder_dir}")
                return False

            # 타겟 이미지의 해시값 미리 계산
            target_hash = imagehash.phash(target_pil_obj)

            # files/placeholders 폴더 내의 모든 샘플 이미지와 대조
            for filename in os.listdir(placeholder_dir):
                if not filename.lower().endswith(('.png', '.jpg', '.jpeg', '.gif')):
                    continue
                    
                sample_path = os.path.join(placeholder_dir, filename)
                try:
                    with Image.open(sample_path) as sample_img:
                        sample_hash = imagehash.phash(sample_img)
                        
                        # 해시 차이가 5 이하(거의 동일)면 플레이스홀더로 간주
                        if target_hash - sample_hash <= 5:
                            logger.debug(f"[{cls.site_name}] Target image matches placeholder sample '{filename}'. Marking as fake image.")
                            return True
                except Exception as e_sample:
                    logger.warning(f"[{cls.site_name}] 대체 이미지 비교용 표본 처리 실패: {filename} — {e_sample}")

            return False
            
        except Exception as e:
            logger.error(f"[{cls.site_name}] 대체 이미지 여부 확인 실패: {e}")
            return False


    # =========================================================================
    # AI Detection Methods (MediaPipe Face)
    # -------------------------------------------------------------------------

    @classmethod
    def _detect_body(cls, open_cv_image):
        if not cls.config.get('use_pose_landmarker'): return False, []

        try:
            import cv2
            import numpy as np
            import mediapipe as mp
            from mediapipe.tasks import python
            from mediapipe.tasks.python import vision
        except ImportError as e:
            logger.warning(f"[{cls.site_name}] Missing libraries for Pose Landmarker: {e}")
            return False, []
            
        os.environ['TF_CPP_MIN_LOG_LEVEL'] = '2'

        model_path = cls.config.get('pose_landmarker_model_path')
        if not model_path or not os.path.exists(model_path):
            logger.error(f"[{cls.site_name}] Pose Model file missing: {model_path}")
            return False, []

        try:
            body_thresh = cls.config.get('smart_crop_body_threshold')
            
            h, w = open_cv_image.shape[:2]
            img_rgb = cv2.cvtColor(open_cv_image, cv2.COLOR_BGR2RGB)
            mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=img_rgb)

            base_options = python.BaseOptions(model_asset_path=model_path)
            options = vision.PoseLandmarkerOptions(
                base_options=base_options,
                num_poses=5, 
                min_pose_detection_confidence=body_thresh,
                min_pose_presence_confidence=body_thresh,
                min_tracking_confidence=0.5
            )
            
            with vision.PoseLandmarker.create_from_options(options) as landmarker:
                detection_result = landmarker.detect(mp_image)

            if not detection_result.pose_landmarks:
                return False, []

            people_list = []
            
            for idx, landmarks in enumerate(detection_result.pose_landmarks):
                # 1. 랜드마크 추출
                nose = landmarks[0]
                l_eye, r_eye = landmarks[2], landmarks[5]
                l_ear, r_ear = landmarks[7], landmarks[8]
                l_sh, r_sh = landmarks[11], landmarks[12]
                l_hip, r_hip = landmarks[23], landmarks[24]
                
                limb_indices = [13, 14, 25, 26]
                visible_limbs_subset_x = []
                for li in limb_indices:
                    if landmarks[li].visibility > 0.5:
                        visible_limbs_subset_x.append(landmarks[li].x)

                visible_ears_x = []
                if l_ear.visibility > 0.5: visible_ears_x.append(l_ear.x)
                if r_ear.visibility > 0.5: visible_ears_x.append(r_ear.x)

                # 2. 좌표 그룹핑 (Torso Only for Base Box)
                pts_torso = [l_sh, r_sh, l_hip, r_hip]
                x_torso = [p.x for p in pts_torso]
                y_torso = [p.y for p in pts_torso]

                if min(x_torso) < -0.2 or max(x_torso) > 1.2: continue

                # [Hip Bias Logic] 무게중심 계산
                width_sh = abs(l_sh.x - r_sh.x)
                width_hip = abs(l_hip.x - r_hip.x)
                
                sh_cx = (l_sh.x + r_sh.x) / 2
                hip_cx = (l_hip.x + r_hip.x) / 2
                
                # 엉덩이 강조 가중치 (1.2배 이상 크면 2배 가중)
                w_hip = 2.0 if width_hip > width_sh * 1.2 else 1.0
                torso_core_cx = (sh_cx * 1.0 + hip_cx * w_hip) / (1.0 + w_hip)
                
                # Limbs Integration (오탐 방지: 2개 이상일 때만)
                limb_pts = [landmarks[i] for i in limb_indices]
                valid_limbs = [p for p in limb_pts if p.visibility > 0.5]
                
                if len(valid_limbs) >= 2:
                    limbs_cx = sum([p.x for p in valid_limbs]) / len(valid_limbs)
                    cx_float = (torso_core_cx + limbs_cx) / 2.0
                else:
                    cx_float = torso_core_cx
                
                body_cx = int(cx_float * w)
                
                # [Torso Box]
                min_x = int(min(x_torso) * w)
                max_x = int(max(x_torso) * w)
                min_y = int(min(y_torso) * h)
                max_y = int(max(y_torso) * h)
                box_w = max_x - min_x
                box_h = max_y - min_y
                torso_box = (min_x, min_y, box_w, box_h)
                
                # [Full Box] (Log Only)
                all_pts = pts_torso + valid_limbs
                fx1 = int(min([p.x for p in all_pts]) * w)
                fx2 = int(max([p.x for p in all_pts]) * w)
                fy1 = int(min([p.y for p in all_pts]) * h)
                fy2 = int(max([p.y for p in all_pts]) * h)
                full_box = (fx1, fy1, fx2 - fx1, fy2 - fy1)
                
                nose_point = (int(nose.x * w), int(nose.y * h))
                
                # 4. 각도 및 Yaw 계산
                body_angle = 0.0
                is_torso_visible = (l_sh.visibility > 0.5 and r_sh.visibility > 0.5 and 
                                    l_hip.visibility > 0.5 and r_hip.visibility > 0.5)
                
                if is_torso_visible:
                    mid_sh_x = (l_sh.x + r_sh.x) / 2; mid_sh_y = (l_sh.y + r_sh.y) / 2
                    mid_hip_x = (l_hip.x + r_hip.x) / 2; mid_hip_y = (l_hip.y + r_hip.y) / 2
                    body_angle = math.degrees(math.atan2(mid_sh_x - mid_hip_x, -(mid_sh_y - mid_hip_y)))
                elif l_eye.visibility > 0.5 and r_eye.visibility > 0.5:
                    mid_eye_x = (l_eye.x + r_eye.x) / 2; mid_eye_y = (l_eye.y + r_eye.y) / 2
                    body_angle = math.degrees(math.atan2(mid_eye_x - nose.x, -(mid_eye_y - nose.y)))

                # 5. 가상 얼굴 박스 생성 (Robust Logic)
                face_w_float = 0.0
                source_name = "Init"

                def get_dist(p1, p2):
                    return ((p1.x - p2.x)**2 + (p1.y - p2.y)**2)**0.5

                # A. Torso Scale Calculation
                torso_scale = 0.0
                if is_torso_visible:
                    diag_1 = get_dist(l_sh, r_hip)
                    diag_2 = get_dist(r_sh, l_hip)
                    side_1 = get_dist(l_sh, l_hip)
                    side_2 = get_dist(r_sh, r_hip)
                    width_sh = get_dist(l_sh, r_sh)
                    width_hip = get_dist(l_hip, r_hip)
                    torso_scale = max(diag_1, diag_2, side_1, side_2, width_sh, width_hip)

                body_width_ratio = box_w / w if w > 0 else 0

                def is_valid_part(part_size, min_ratio=0.2):
                    if torso_scale > 0:
                        return part_size > (torso_scale * min_ratio)
                    if body_width_ratio == 0: return False
                    return part_size > (body_width_ratio * min_ratio)

                # B. Size Estimation
                dist_ear = get_dist(l_ear, r_ear) if (l_ear.visibility > 0.5 and r_ear.visibility > 0.5) else 0.0
                dist_eye = get_dist(l_eye, r_eye) if (l_eye.visibility > 0.5 and r_eye.visibility > 0.5) else 0.0
                dist_sh  = get_dist(l_sh, r_sh)   if (l_sh.visibility > 0.5 and r_sh.visibility > 0.5) else 0.0
                
                min_valid_face = (torso_scale * 0.1) if torso_scale > 0 else 0.02

                if dist_ear > min_valid_face:
                    face_w_float = dist_ear * 1.8
                    source_name = "Ears"
                elif dist_eye > min_valid_face:
                    face_w_float = dist_eye * 3.0
                    source_name = "Eyes"
                elif torso_scale > 0:
                    # [Logic 2] Torso Scale Based
                    std_face_w = torso_scale * 0.22
                    min_valid_sh = torso_scale * 0.3
                    
                    if dist_sh > min_valid_sh:
                        face_w_float = dist_sh * 0.6
                        source_name = "Shoulders(Wide)"
                    else:
                        face_w_float = std_face_w
                        source_name = "TorsoStd"
                else:
                    # [Logic 3] Fallback
                    l_arm = get_dist(l_sh, landmarks[13]) if (l_sh.visibility > 0.5 and landmarks[13].visibility > 0.5) else 0
                    r_arm = get_dist(r_sh, landmarks[14]) if (r_sh.visibility > 0.5 and landmarks[14].visibility > 0.5) else 0
                    dist_arm = max(l_arm, r_arm)
                    
                    if dist_arm > 0 and is_valid_part(dist_arm, 0.2): 
                        face_w_float = dist_arm * 0.7
                        source_name = "Arms"
                    elif dist_sh > 0 and is_valid_part(dist_sh, 0.2): 
                        face_w_float = dist_sh * 0.6
                        source_name = "Shoulders(Only)"
                    else:
                        face_w_float = max(0.15, body_width_ratio * 0.5)
                        source_name = "BodyFallback"

                # C. Final Validations
                if face_w_float > 0.6: face_w_float = 0.6
                
                face_w = int(face_w_float * w)
                face_h = int(face_w * 1.2)
                
                # 중심점 보정
                if dist_ear > 0:
                    mid_ear_x = (l_ear.x + r_ear.x) / 2
                    mid_ear_y = (l_ear.y + r_ear.y) / 2
                    face_cx = int(((nose.x + mid_ear_x) / 2) * w)
                    face_cy = int(((nose.y + mid_ear_y) / 2) * h)
                else:
                    face_cx = nose_point[0]
                    face_cy = nose_point[1]
                
                face_cy -= int(face_h * 0.15)
                v_box = (face_cx - face_w//2, face_cy - face_h//2, face_w, face_h)
                v_x1 = face_cx - face_w//2
                v_x2 = v_x1 + face_w

                # 6. 점수 계산
                area = (max_x - min_x) * (max_y - min_y)
                avg_presence = sum([p.presence for p in pts_torso]) / 4.0
                score = (area * 0.8) + (avg_presence * 0.2)

                people_list.append({
                    'cx': body_cx,
                    'cx_float': cx_float,
                    'box': torso_box,
                    'full_box': full_box,
                    'nose': nose_point,
                    'nose_x_float': nose.x,
                    'angle': body_angle,
                    'score': score,
                    'limbs_subset_x': visible_limbs_subset_x,
                    'ears_x': visible_ears_x,
                    'virtual_face': {
                        'box': v_box, 'w': face_w, 'h': face_h,
                        'cx': face_cx, 'cy': face_cy,
                        'x1': v_x1, 'x2': v_x2,
                        'source': source_name
                    }
                })

            people_list.sort(key=lambda x: x['score'], reverse=True)
            
            try:
                log_msg = f"[{cls.site_name}] MP-Pose: {len(people_list)} bodies found."
                for i, p in enumerate(people_list):
                    n_limbs = len(p.get('limbs_subset_x', []))
                    
                    vf = p['virtual_face']
                    v_info = f"V.Face:[Src:{vf['source']} W:{vf['w']} Box:{vf['box']}]"
                    f_box = p.get('full_box', p['box'])
                    
                    log_msg += f"\n    #{i+1} [Body] Score:{p['score']:.0f} Ang:{p['angle']:.1f} {v_info} Torso:{p['box']} Limbs:{n_limbs}{f_box}"
                logger.debug(log_msg)
            except Exception: pass
            
            return True, people_list

        except Exception as e:
            logger.error(f"[{cls.site_name}] MediaPipe Pose Error: {e}")
            return False, []


    @classmethod
    def _detect_face(cls, open_cv_image, threshold=None, people_list=None, roi=None):
        try:
            import cv2
            import numpy as np
            import mediapipe as mp
            from mediapipe.tasks import python
            from mediapipe.tasks.python import vision
        except ImportError as e:
            logger.warning(f"[{cls.site_name}] Missing libraries for Face Landmarker: {e}")
            return False, []

        model_path = cls.config.get('face_landmarker_model_path') 
        if not model_path or not os.path.exists(model_path):
            if not roi: logger.error(f"[{cls.site_name}] Face Model file missing: {model_path}")
            return False, []

        if threshold is None:
            threshold = cls.config.get('smart_crop_face_threshold')

        try:
            # 1. ROI 처리
            if roi:
                rx, ry, rw, rh = roi
                h_img, w_img = open_cv_image.shape[:2]
                rx = max(0, rx); ry = max(0, ry)
                rw = min(rw, w_img - rx); rh = min(rh, h_img - ry)
                if rw <= 10 or rh <= 10: return False, []
                detect_image_np = open_cv_image[ry:ry+rh, rx:rx+rw]
                offset_x, offset_y = rx, ry
                img_h, img_w = rh, rw
            else:
                offset_x, offset_y = 0, 0
                img_h, img_w = open_cv_image.shape[:2]
                detect_image_np = open_cv_image

            detect_image_np = cv2.cvtColor(detect_image_np, cv2.COLOR_BGR2RGB)
            mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=detect_image_np)

            # 2. Landmarker 인스턴스
            if not hasattr(cls, '_mp_face_landmarker_instance'):
                base_options = python.BaseOptions(model_asset_path=model_path)
                options = vision.FaceLandmarkerOptions(
                    base_options=base_options,
                    output_face_blendshapes=False,
                    output_facial_transformation_matrixes=False,
                    num_faces=5,
                    min_face_detection_confidence=threshold,
                    min_face_presence_confidence=threshold,
                )
                cls._mp_face_landmarker_instance = vision.FaceLandmarker.create_from_options(options)
            
            landmarker = cls._mp_face_landmarker_instance
            detection_result = landmarker.detect(mp_image)
            
            # 3. 결과 파싱
            detected_faces = []
            if detection_result.face_landmarks:
                for face_landmarks in detection_result.face_landmarks:
                    xs = [l.x for l in face_landmarks]
                    ys = [l.y for l in face_landmarks]
                    
                    min_x, max_x = min(xs), max(xs)
                    min_y, max_y = min(ys), max(ys)
                    
                    box_x = int(min_x * img_w) + offset_x
                    box_y = int(min_y * img_h) + offset_y
                    box_w = int((max_x - min_x) * img_w)
                    box_h = int((max_y - min_y) * img_h)
                    
                    if box_w <= 0 or box_h <= 0: continue

                    face_cx = box_x + (box_w // 2)
                    face_cy = box_y + (box_h // 2)
                    area = box_w * box_h
                    
                    # 각도 계산
                    roll_angle = 0.0
                    yaw_angle = 0.0
                    try:
                        l_eye = face_landmarks[33]; r_eye = face_landmarks[263]
                        nose = face_landmarks[1]
                        l_cheek = face_landmarks[454]; r_cheek = face_landmarks[234]
                        
                        dy = (r_eye.y - l_eye.y) * img_h
                        dx = (r_eye.x - l_eye.x) * img_w
                        roll_angle = math.degrees(math.atan2(dy, dx))
                        
                        dist_l = abs(nose.x - l_cheek.x)
                        dist_r = abs(nose.x - r_cheek.x)
                        yaw_ratio = (dist_l - dist_r) / (dist_l + dist_r + 1e-6)
                        yaw_angle = yaw_ratio * 120.0
                    except: pass

                    detected_faces.append({
                        'cx': face_cx, 'cy': face_cy,
                        'w': box_w, 'h': box_h, 
                        'x1': box_x, 'x2': box_x + box_w,
                        'area': area,
                        'score': float(area),
                        'angle': roll_angle,
                        'yaw': yaw_angle,
                        'body_idx': -1, 'is_virtual': False,
                        'box': (box_x, box_y, box_w, box_h)
                    })

            if not detected_faces and not roi:
                logger.debug(f"[{cls.site_name}] MP-Face: No faces detected. (Threshold: {threshold})")

            # 4. 매칭 및 가상 얼굴 추가
            valid_faces = []
            if people_list:
                for b_idx, person in enumerate(people_list):
                    nx, ny = person['nose']
                    best_match = None
                    min_dist = float('inf')
                    
                    for face in detected_faces:
                        if face['body_idx'] != -1: continue
                        diag = (face['w']**2 + face['h']**2)**0.5
                        dist = ((face['cx'] - nx)**2 + (face['cy'] - ny)**2)**0.5
                        
                        if dist < diag * 1.5:
                            if dist < min_dist:
                                min_dist = dist
                                best_match = face
                                
                    if best_match:
                        best_match['body_idx'] = b_idx
                        best_match['score'] *= 2.0
                        valid_faces.append(best_match)
                    elif person['score'] > 0.2 and not roi:
                        v_face = person['virtual_face']
                        
                        dummy_face = {
                            'cx': v_face['cx'], 'cy': v_face['cy'],
                            'w': v_face['w'], 'h': v_face['h'],
                            'area': v_face['w'] * v_face['h'],
                            'x1': v_face.get('x1', v_face['cx'] - v_face['w']//2),
                            'x2': v_face.get('x2', v_face['cx'] + v_face['w']//2),
                            'score': person['score'] * 50000,
                            'angle': person['angle'], 
                            'yaw': 0.0, 
                            'body_idx': b_idx, 'is_virtual': True,
                            'box': v_face['box'],
                            'source': v_face.get('source', '?')
                        }
                        valid_faces.append(dummy_face)
                        # logger.debug(f"Added Virtual Face for Body {b_idx}")

            # 5. 매칭 안 된 얼굴 처리 (Unmatched Real Faces)
            if not roi:
                remaining_faces = [f for f in detected_faces if f['body_idx'] == -1]
                main_face = valid_faces[0] if valid_faces else None
                for sub in remaining_faces:
                    if main_face:
                        size_diff_ratio = abs(sub['area'] - main_face['area']) / max(sub['area'], main_face['area'])
                        if size_diff_ratio > 0.8: continue
                        dist = ((sub['cx'] - main_face['cx'])**2 + (sub['cy'] - main_face['cy'])**2)**0.5
                        main_diag = (main_face['w']**2 + main_face['h']**2)**0.5
                        if dist > main_diag * 3.0: continue
                        valid_faces.append(sub)
                    else:
                        valid_faces.append(sub)
            else:
                # ROI Rescue 모드: 가장 큰 얼굴 선택
                if not valid_faces and detected_faces:
                    detected_faces.sort(key=lambda x: x['score'], reverse=True)
                    valid_faces.append(detected_faces[0])

            valid_faces.sort(key=lambda x: x['score'], reverse=True)

            try:
                log_header = "MP-Face (Rescue)" if roi else "MP-Face"
                log_msg = f"[{cls.site_name}] {log_header}: {len(valid_faces)} valid / {len(detected_faces)} detected."
                
                for i, f in enumerate(valid_faces):
                    f_type = "Virtual" if f.get('is_virtual') else "Real"
                    b_str = f"Body:{f.get('body_idx', -1)}"
                    yaw_val = f.get('yaw', 0.0)
                    ang_val = f.get('angle', 0.0)
                    src_str = f" Src:{f.get('source', '')}" if f_type == "Virtual" else ""
                    
                    log_msg += f"\n    #{i+1} [{f_type}] Score:{f['score']:.0f} W:{f['w']} Ang:{ang_val:.1f} Yaw:{yaw_val:.1f} {b_str}{src_str} Box:{f['box']}"
                
                if valid_faces or roi: logger.debug(log_msg)
            except Exception as e:
                logger.error(f"Log Error: {e}")

            return True, valid_faces

        except Exception as e:
            logger.error(f"[{cls.site_name}] MediaPipe Face Error: {e}")
            return False, []


    @classmethod
    def _attempt_face_rescue(cls, image, virtual_face, body_angle, thresh):
        vx, vy, vw, vh = virtual_face['box']
        # 가상 얼굴 중심점
        vcx = vx + vw // 2
        vcy = vy + vh // 2
        
        img_h, img_w = image.shape[:2]
        
        # 확장 스케일(가상 얼굴 크기 기준)
        scales = [1.5, 2.0, 3.0]
        
        # 1. MediaPipe Scan
        for scale in scales:
            roi_w = int(vw * scale)
            roi_h = int(vh * scale)
            
            roi_x = max(0, vcx - roi_w // 2)
            roi_y = max(0, vcy - roi_h // 2)
            
            roi_x = min(roi_x, img_w - roi_w)
            roi_y = min(roi_y, img_h - roi_h)
            if roi_x < 0: roi_x = 0; roi_w = img_w
            if roi_y < 0: roi_y = 0; roi_h = img_h

            if roi_w <= 10 or roi_h <= 10: continue

            roi = (roi_x, roi_y, roi_w, roi_h)

            logger.debug(f"[{cls.site_name}] Rescue[MP] Trying Scale {scale}x ROI:{roi} Thresh:{thresh}")

            res_mp = cls._detect_face(image, threshold=thresh, roi=roi)
            if res_mp and res_mp[1]:
                face = res_mp[1][0]
                logger.debug(f"[{cls.site_name}] Rescue[MP] Success at Scale {scale}x")
                return face
        
        return None


    @classmethod
    def _center_crop_poster(cls, image, target_ratio=1.4225):
        width, height = image.size
        crop_width = min(width, max(1, int(height / target_ratio)))
        crop_height = min(height, max(1, int(width * target_ratio)))
        left, top = (width - crop_width) // 2, (height - crop_height) // 2
        cropped = image.crop((left, top, left + crop_width, top + crop_height))
        cropped.info['_source_format'] = image.format or image.info.get('_source_format')
        return cropped

    @classmethod
    def _smart_crop_image(cls, pil_image, target_ratio=1.4225):
        if not cls.config.get('use_smart_crop'):
            return None

        try:
            import cv2
            import numpy as np
            import mediapipe as mp
        except ImportError as e:
            logger.warning(f"[{cls.site_name}] Required libraries not installed. Skipping Smart Crop. ({e})")
            return cls._center_crop_poster(pil_image, target_ratio) if cls.module_char in ('W', 'E') else None

        open_cv_image = np.array(pil_image)
        if pil_image.mode == 'RGB': open_cv_image = open_cv_image[:, :, ::-1].copy()
        elif pil_image.mode == 'RGBA': open_cv_image = cv2.cvtColor(open_cv_image, cv2.COLOR_RGBA2BGR)
        
        h, w = open_cv_image.shape[:2]
        current_ratio = h / float(w) if w > 0 else 0

        # 비율 판별 (가로형 vs 이미 적절한 세로 포스터 vs 핸드폰 촬영 등 초세로형)
        is_landscape = (current_ratio < 1.25)
        is_ultra_tall = (current_ratio >= 1.55)

        # 이미 목표 비율(1.4225)과 유사한 일반 세로 포스터 범위는 크롭 불필요
        if not is_landscape and not is_ultra_tall:
            logger.debug(f"[{cls.site_name}] Smart Crop 건너뜀: 이미 포스터 규격 범위의 세로 이미지 ({w}x{h}, 비율:{current_ratio:.3f})")
            return None
        
        # detect_image = cls._apply_clahe(open_cv_image) # 필터링이 오히려 해가 되는 경우가 있음...옵션화?
        detect_image = open_cv_image
        
        body_res = cls._detect_body(detect_image)
        people_list = body_res[1]
        
        face_res = cls._detect_face(detect_image, people_list=people_list)
        valid_faces = face_res[1]
        
        # Rescue Phase (with Safety Check)
        if any(f.get('is_virtual') for f in valid_faces):
            rescued_list = []
            
            for face in valid_faces:
                if face.get('is_virtual'):
                    # [Safety Check]
                    body_idx = face.get('body_idx', -1)
                    if body_idx == -1: continue 
                    
                    body = people_list[body_idx]
                    
                    # 크기 검증: 몸통 너비(tw)의 1.5배 OR 높이(th)의 0.6배 중 하나만 만족하면 OK
                    body_w = body['box'][2]; body_h = body['box'][3]
                    is_size_safe = (face['w'] < body_w * 1.5) or (face['w'] < body_h * 0.6)

                    # 거리 검증: 몸통 너비의 2.0배 이내 OR 높이의 0.5배 이내
                    tx, ty, tw, th = body['box']
                    tcx, tcy = tx + tw//2, ty + th//2 
                    dist_y = abs(face['cy'] - tcy)
                    dist_x = abs(face['cx'] - tcx)
                    is_dist_safe = (dist_y < th * 1.5) and (dist_x < max(tw * 2.0, th * 0.5))

                    is_safe = is_size_safe and is_dist_safe
                    if not is_safe:
                        logger.debug(f"[{cls.site_name}] Virtual Face Unsafe (Body:{body_idx}). Will drop if rescue fails.")

                    # Rescue 시도 (Unsafe라도 시도함)
                    rescue_thresh = cls.config.get('smart_crop_face_rescue_threshold')
                    rescued_face = cls._attempt_face_rescue(detect_image, face, body, rescue_thresh)
                    
                    if rescued_face:
                        # 성공: 진짜 얼굴 사용 (Safety 무관)
                        rescued_face['body_idx'] = body_idx
                        rescued_list.append(rescued_face)
                        logger.debug(f"[{cls.site_name}] Rescue Success! (Score:{rescued_face['score']:.0f})")
                    else:
                        # 실패: Safe한 경우만 Fallback 사용
                        if is_safe:
                            logger.debug(f"[{cls.site_name}] Rescue Failed. Using Safe Virtual Face.")
                            rescued_list.append(face)
                        else:
                            logger.debug(f"[{cls.site_name}] Rescue Failed & Unsafe. Dropping.")
                else:
                    rescued_list.append(face)

            valid_faces = rescued_list

        # Multi-face Filtering
        final_faces = []
        for f in valid_faces:
            if not f.get('is_virtual') or f.get('body_idx') == 0:
                final_faces.append(f)
                if f.get('is_virtual'):
                    logger.debug(f"[{cls.site_name}] Keep Main Body Virtual Face.")

        if final_faces:
            valid_faces = final_faces
            valid_faces.sort(key=lambda x: x['score'], reverse=True)
        else:
            logger.debug(f"[{cls.site_name}] No valid faces found after filtering.")
            if cls.module_char in ('W', 'E') and is_landscape:
                logger.debug(f"[{cls.site_name}] 얼굴/신체 인식 실패 -> 중앙 기준 세로 크롭")
                return cls._center_crop_poster(pil_image, target_ratio)
            return None

        main_face = valid_faces[0]

        # 세로로 아주 긴 이미지(핸드폰 세로 촬영 등)인 경우: 너비 100% 보존 및 높이 기준 인물 중심 크롭
        if is_ultra_tall:
            target_h = int(w * target_ratio)
            logger.debug(f"[{cls.site_name}] Smart Crop: 초세로형 이미지 감지 ({w}x{h}, 비율:{current_ratio:.3f}). 너비 100% 보존 및 위아래 인물 중심 크롭 (목표높이:{target_h})")

            face_cy = main_face.get('cy', h // 2)
            face_h = main_face.get('h', 0)

            # 포스터 상단 1/3 지점에 얼굴이 오도록 이상적 헤드룸 마진 산출
            head_margin = int(face_h * 0.4)
            ideal_y1 = face_cy - (target_h // 3) - head_margin

            crop_y1 = max(0, ideal_y1)
            crop_y2 = crop_y1 + target_h

            if crop_y2 > h:
                crop_y2 = h
                crop_y1 = max(0, h - target_h)

            cropped = pil_image.crop((0, crop_y1, w, crop_y2))
            cropped.info['_source_format'] = pil_image.format or pil_image.info.get('_source_format')
            return cropped

        # Center Calculation Phase (일반 가로 이미지에 대한 기존 가로 크롭 파이프라인)
        final_center_x = None
        target_w = int(h / target_ratio)
        
        def get_face_weight(angle):
            min_w = cls.config.get('smart_crop_face_weight_min', 0.3)
            max_w = cls.config.get('smart_crop_face_weight_max', 0.9)
            abs_angle = abs(angle)
            if abs_angle > 90: abs_angle = 180 - abs_angle
            ratio = abs_angle / 90.0
            return min_w + (max_w - min_w) * ratio

        shifted_cx = None
        is_multi_face = False

        # Multi-face Logic
        if len(valid_faces) > 1:
            for sub_face in valid_faces[1:]:
                # 메인 얼굴과 서브 얼굴
                f1 = valid_faces[0]
                f2 = sub_face
                
                # 기본: 정중앙 (0.5 : 0.5)
                w1 = 0.5
                
                # Virtual Face Weighting (위치가 부정확할 수 있으므로, 잘림 방지)
                if f1.get('is_virtual'):
                    w1 = 0.55
                
                # 중심점 계산
                mid_point = int(f1['cx'] * w1 + f2['cx'] * (1.0 - w1))
                
                half_crop = target_w // 2
                crop_x1 = mid_point - half_crop
                crop_x2 = mid_point + half_crop
                
                # Tolerance Check (가상 얼굴일 경우 Tolerance 여유 없음 -> 마진 증가)
                tol_factor_1 = 0.2 if f1.get('body_idx') != -1 else 0.3
                if f1.get('is_virtual'): tol_factor_1 = 0.0
                
                tol_1 = f1['w'] * tol_factor_1
                tol_2 = f2['w'] * 0.2
                
                safe_x1 = f1['x1'] + tol_1
                safe_x2 = f2['x2'] - tol_2
                
                # x1(왼쪽얼굴)이 x2(오른쪽얼굴)보다 왼쪽에 있다고 가정하고 정렬
                if safe_x1 > safe_x2: safe_x1, safe_x2 = safe_x2, safe_x1
                
                if crop_x1 <= safe_x1 and crop_x2 >= safe_x2:
                    shifted_cx = mid_point
                    is_multi_face = True
                    logger.debug(f"[{cls.site_name}] Smart Crop: Multi-face Shift applied (Weight:{w1:.2f}).")
                    break

        if shifted_cx:
            final_center_x = shifted_cx
        else:
            # Single Face Logic (Shift-based)
            main_body = None
            if main_face.get('body_idx') != -1 and people_list:
                main_body = people_list[main_face['body_idx']]

            # 1. Base Center: Torso Center (or Face if no body)
            if main_body:
                base_center = main_body['cx'] # Torso Center
            else:
                base_center = main_face['cx']
            
            final_center_x = base_center
            
            # Calculate Shifts (S_face, S_limb, S_gaze)
            shift_face = 0
            shift_limb = 0
            shift_gaze = 0
            
            # [LOG] Shift Details
            log_details = []

            # Face Shift
            if main_body:
                fw_weight = get_face_weight(main_body['angle'])
                if main_face.get('is_virtual'): 
                    abs_angle = abs(main_body['angle'])
                    if abs_angle > 90: abs_angle = 180 - abs_angle
                    virtual_weight = 0.6 + (0.3 * (abs_angle / 90.0))
                    fw_weight = max(fw_weight, virtual_weight)
                
                shift_face = int((main_face['cx'] - main_body['cx']) * fw_weight)
                log_details.append(f"Face:{shift_face}(W:{fw_weight:.2f})")

            # Limbs Shift
            if main_body:
                limbs = main_body.get('limbs_subset_x', [])
                if limbs and len(limbs) >= 2:
                    torso_cx = main_body['cx_float'] # Torso Center
                    
                    # 1. Full Body Center (Geometry Center)
                    # 팔다리 뻗은 범위의 중심
                    all_x = limbs + [torso_cx]
                    full_min = min(all_x)
                    full_max = max(all_x)
                    full_cx = (full_min + full_max) / 2.0
                    
                    # 2. Raw Shift Amount (Torso -> Full 방향)
                    raw_shift = (full_cx - torso_cx) * w # 픽셀 단위 변환
                    
                    # 3. Damping Factors
                    # 3-1. Size Damping (Target Width 기준)
                    full_width_px = (full_max - full_min) * w 
                    width_ratio_to_crop = full_width_px / target_w
                    
                    size_damp = cls._calculate_damping_factor(
                        width_ratio_to_crop, 
                        min_val=0.7, # 크롭 폭의 70% 이하면 100% 이동 허용
                        max_val=1.0, # 크롭 폭의 100% 이상이면 0% (이동 불가)
                        max_scale=1.0, 
                        curve_type='linear'
                    )
                    
                    # 3-2. Angle Damping
                    # 누울수록(90도) 이동 줄임
                    abs_angle = abs(main_body['angle'])
                    if abs_angle > 90: abs_angle = 180 - abs_angle
                    angle_damp = cls._calculate_damping_factor(
                        abs_angle, 
                        min_val=10.0, 
                        max_val=60.0, 
                        max_scale=1.0, 
                        curve_type='linear'
                    )
                    
                    # 4. Final Calculation
                    # 최대 이동폭 제한: 크롭 너비의 30%
                    max_limb_shift = int(target_w * 0.3)
                    
                    # 가중치 적용 (기본 50% 강도 * 댐핑들)
                    # "토르소와 팔다리의 중간점" = 50% 이동
                    base_strength = 0.5 
                    
                    shift_limb = int(raw_shift * base_strength * size_damp * angle_damp)
                    
                    # Clamp
                    shift_limb = max(-max_limb_shift, min(max_limb_shift, shift_limb))
                    
                    if abs(shift_limb) <= 10: shift_limb = 0

                    log_details.append(f"Limb:{shift_limb}(Sz:{size_damp:.2f}, An:{angle_damp:.2f})")

            # Gaze Shift
            face_yaw = main_face.get('yaw', 0.0)
            fw = main_face['w']
            
            yaw_trust_factor = 0.0
            if fw >= 200: yaw_trust_factor = 1.0
            elif fw >= 80: yaw_trust_factor = (fw - 80) / (200 - 80)

            if abs(face_yaw) > 5 and yaw_trust_factor > 0:
                cancel_gaze = False
                if main_body:
                    b_angle = main_body['angle']
                    limbs_count = len(main_body.get('limbs_subset_x', []))
                    
                    if limbs_count >= 2:
                        if abs(b_angle) > 5 and (b_angle * face_yaw > 0):
                            cancel_gaze = True
                            log_details.append("Gaze:Cross")
                
                if not cancel_gaze:
                    shift_ratio = -(face_yaw / 60.0) 
                    shift_ratio = max(-1.0, min(1.0, shift_ratio))
                    calc_gaze = int(fw * shift_ratio * 0.8)

                    face_ratio = fw / w
                    size_damp = cls._calculate_damping_factor(face_ratio, 0.1, 0.3, 1.0, 'linear')
                    
                    angle_damp = 1.0
                    if main_body:
                        abs_angle = abs(main_body['angle'])
                        if abs_angle > 90: abs_angle = 180 - abs_angle
                        angle_damp = cls._calculate_damping_factor(abs_angle, 0.0, 30.0, 1.0, 'linear')

                    shift_gaze = int(calc_gaze * yaw_trust_factor * size_damp * angle_damp)
                    if abs(shift_gaze) <= 5: shift_gaze = 0
                    
                    log_details.append(f"Gaze:{shift_gaze}(Tr:{yaw_trust_factor:.1f}, Sz:{size_damp:.1f}, An:{angle_damp:.1f})")

            # Merge Shifts
            shifts = [shift_face, shift_limb, shift_gaze]
            pos_shifts = [s for s in shifts if s > 0]
            neg_shifts = [s for s in shifts if s < 0]
            
            total_shift = 0
            if pos_shifts: total_shift += max(pos_shifts)
            if neg_shifts: total_shift += min(neg_shifts)
            
            final_center_x += total_shift
            
            details_str = ", ".join(log_details)
            logger.debug(f"[{cls.site_name}] Shift Info: Base:{base_center} -> Final:{final_center_x} | {details_str}")

            # Tilt Correction
            tilt_angle = main_face.get('angle', 0.0)
            if abs(tilt_angle) > 10:
                eff_angle = abs(tilt_angle)
                if eff_angle > 90: eff_angle = 180 - eff_angle
                shift_px = int(main_face['w'] * eff_angle * 0.001 * 1.5)
                
                if tilt_angle > 0: final_center_x += shift_px
                else: final_center_x -= shift_px

            # Safety: Torso Protection
            if main_body:
                torso_cx = main_body['cx']
                torso_w = main_body['box'][2]
                
                limit_rule = int(target_w * 0.15)
                margin = target_w - torso_w
                
                limit = limit_rule
                if margin > 0:
                    pad = int(torso_w * 0.05)
                    limit_phys = max(0, (margin // 2) - pad)
                    limit = min(limit_rule, limit_phys)
                
                drift = final_center_x - torso_cx
                if abs(drift) > limit:
                    prev_x = final_center_x
                    if drift > 0: final_center_x = torso_cx + limit
                    else: final_center_x = torso_cx - limit
                    logger.debug(f"[{cls.site_name}] Torso Protect: {prev_x} -> {final_center_x} (Limit:{limit})")

        # --- Final Crop ---
        half_crop = target_w // 2
        crop_x1 = final_center_x - half_crop
        crop_x2 = final_center_x + half_crop
        
        # Safety: Fit Face (Cosine S-Curve + Directional)
        if not is_multi_face and main_face['w'] > 0:
            fx1, fx2, fw = main_face['x1'], main_face['x2'], main_face['w']
            if fw < target_w:
                face_ratio = fw / target_w
                padding_multiplier = cls._calculate_damping_factor(
                    face_ratio, 0.1, 1.0, 0.5, 'cosine'
                )
                base_padding = int(fw * padding_multiplier)
                
                yaw = main_face.get('yaw', 0.0)
                abs_yaw = abs(yaw)
                max_dir_pad = int(target_w * 0.05)
                extra_pad = 0
                
                if abs_yaw > 20:
                    ratio = min(1.0, (abs_yaw - 20) / 80.0)
                    extra_pad = int(max_dir_pad * ratio)

                pad_left = base_padding
                pad_right = base_padding
                
                if yaw < 0: pad_right = max(base_padding, extra_pad)
                else:       pad_left = max(base_padding, extra_pad)
                
                safe_fx1 = fx1 - pad_left
                safe_fx2 = fx2 + pad_right
                
                req_width = safe_fx2 - safe_fx1
                if req_width > target_w:
                    overflow = req_width - target_w
                    if yaw < -20:   safe_fx1 += overflow
                    elif yaw > 20:  safe_fx2 -= overflow
                    else:
                        safe_fx1 += overflow // 2
                        safe_fx2 -= overflow // 2

                if crop_x1 > safe_fx1:
                    diff = crop_x1 - safe_fx1
                    crop_x1 = safe_fx1
                    crop_x2 = safe_fx1 + target_w
                    logger.debug(f"[{cls.site_name}] Fit Face: LEFT {diff}px (Base:{base_padding}, Extra:{extra_pad})")
                elif crop_x2 < safe_fx2:
                    diff = safe_fx2 - crop_x2
                    crop_x2 = safe_fx2
                    crop_x1 = safe_fx2 - target_w
                    logger.debug(f"[{cls.site_name}] Fit Face: RIGHT {diff}px (Base:{base_padding}, Extra:{extra_pad})")

        # 원본 너비 경계를 초과하지 않도록 안전 클램핑
        if crop_x1 < 0:
            crop_x1 = 0
            crop_x2 = min(w, target_w)
        elif crop_x2 > w:
            crop_x2 = w
            crop_x1 = max(0, w - target_w)

        cropped = pil_image.crop((crop_x1, 0, crop_x2, h))
        cropped.info['_source_format'] = pil_image.format or pil_image.info.get('_source_format')
        return cropped


    @staticmethod
    def _calculate_damping_factor(current_val, min_val, max_val, max_scale=1.0, curve_type='cosine'):
        """
        입력값에 따라 감쇠 계수를 계산하는 헬퍼 메서드.
        :param current_val: 현재 값 (예: 얼굴 비율, 각도)
        :param min_val: 감쇠 시작 임계값 (이 값 이하에서는 max_scale 반환)
        :param max_val: 감쇠 종료 임계값 (이 값 이상에서는 0.0 반환)
        :param max_scale: 최대 반환값 (기본 1.0)
        :param curve_type: 'linear' (선형), 'cosine' (S자 곡선), 'concave' (오목, 2차함수)
        :return: 감쇠된 계수 (0.0 ~ max_scale)
        """
        # 1. 범위 벗어나는 경우 처리
        if current_val <= min_val:
            return float(max_scale)
        if current_val >= max_val:
            return 0.0

        # 2. 정규화 (0.0 ~ 1.0)
        # min일 때 0.0, max일 때 1.0
        t = (current_val - min_val) / (max_val - min_val)

        # 3. 곡선 적용 (팩터는 1.0 -> 0.0 으로 가야 함)
        factor = 0.0
        if curve_type == 'cosine':
            # S-Curve: (1 + cos(πt)) / 2
            # 양 끝은 완만하고 중간이 가파른 형태
            factor = (1.0 + math.cos(math.pi * t)) / 2.0
        
        elif curve_type == 'linear':
            # 직선 감소
            factor = 1.0 - t
            
        elif curve_type == 'concave': # (예: 제곱 함수)
            # 초반에 급격히 줄고 나중에 천천히 0으로
            factor = (1.0 - t) ** 2.0
            
        else: # Default Linear
            factor = 1.0 - t

        return factor * max_scale


    @staticmethod
    def _apply_clahe(image):
        try:
            import cv2

            lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)
            l, a, b = cv2.split(lab)
            clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
            cl = clahe.apply(l)
            limg = cv2.merge((cl, a, b))
            return cv2.cvtColor(limg, cv2.COLOR_LAB2BGR)
        except:
            return image


    # endregion 유틸
    ################################################


    # ---------------------------------------------------------
    # region FlareSolverr Common Methods
    # ---------------------------------------------------------

    @classmethod
    def _get_page_content_flaresolverr(cls, url, validator=None, proxy_url=None, return_solution_url=False):
        """
        FlareSolverr를 사용하여 페이지 내용을 가져옵니다.
        """
        flaresolverr_url = cls.config.get('flaresolverr_url', '').rstrip('/')
        if not flaresolverr_url: 
            logger.error(f"[{cls.site_name}] FlareSolverr URL is not configured!")
            return (None, None, None) if return_solution_url else (None, None)
        
        api_url = f"{flaresolverr_url}/v1"
        payload = {
            "cmd": "request.get",
            "url": url,
            "maxTimeout": 60000,
        }
        
        # 호출 시 지정된 프록시가 있거나 설정에 프록시가 켜져 있으면 전달
        target_proxy = proxy_url or (cls.config.get('proxy_url') if cls.config.get('use_proxy') else None)
        if target_proxy:
            payload["proxy"] = {"url": target_proxy}

        for attempt in range(3):
            # 기존 통과 쿠키가 있다면 재사용
            if getattr(cls, '_cf_cookies', None) and (time.time() - getattr(cls, '_cf_cookie_timestamp', 0) < getattr(cls, 'CF_COOKIE_EXPIRY', 3600)):
                cookies_payload = []
                for k, v in cls._cf_cookies.items():
                    cookies_payload.append({
                        "name": k, 
                        "value": v,
                        "domain": urlparse(url).hostname,
                        "path": "/"
                    })
                payload["cookies"] = cookies_payload

            try:
                logger.debug(f"[{cls.site_name}] Requesting FlareSolverr (Attempt {attempt+1}): {url}")
                res = requests.post(api_url, json=payload, headers={'Content-Type': 'application/json'}, timeout=65)
                
                if res.status_code == 200:
                    data = res.json()
                    if data.get('status') == 'ok':
                        html_source = data['solution']['response']
                        solution_url = data['solution'].get('url') or url
                        tree = html.fromstring(html_source)
                        
                        # 뚫어낸 세션 쿠키 갱신
                        if 'cookies' in data['solution']:
                            new_cookies = {c['name']: c['value'] for c in data['solution']['cookies']}
                            cls._cf_cookies.update(new_cookies)
                            cls._cf_cookie_timestamp = time.time()

                        if validator:
                            if validator(tree):
                                return (tree, html_source, solution_url) if return_solution_url else (tree, html_source)
                            else:
                                logger.debug(f"[{cls.site_name}] FlareSolverr Success but validation failed. Retrying...")
                                time.sleep(2)
                                continue
                        return (tree, html_source, solution_url) if return_solution_url else (tree, html_source)
                    else:
                        logger.warning(f"[{cls.site_name}] FlareSolverr returned error status: {data.get('message', data)}")
                else:
                    logger.warning(f"[{cls.site_name}] FlareSolverr HTTP Error: {res.status_code}")
            except Exception as e:
                logger.error(f"[{cls.site_name}] FlareSolverr Connection Error: {e}")
            
            time.sleep(2)
        
        return (None, None, None) if return_solution_url else (None, None)


    # =========================================================================
    # region Video Fingerprint Calculation (OSHash / pHash)
    # -------------------------------------------------------------------------

    _fingerprint_cache = {}

    @classmethod
    def calculate_oshash(cls, filepath: str) -> str:
        """
        Stash/OpenSubtitles 공식 OSHash 알고리즘 (인메모리 캐시 적용)
        """
        if not filepath:
            logger.debug("[Fingerprint:OSHASH] 파일 경로가 전달되지 않았습니다.")
            return None

        if not os.path.exists(filepath):
            logger.debug(f"[Fingerprint:OSHASH] 파일이 존재하지 않습니다: '{filepath}'")
            return None

        try:
            file_stat = os.stat(filepath)
            cache_key = f"oshash_{filepath}_{file_stat.st_mtime}_{file_stat.st_size}"
            if cache_key in cls._fingerprint_cache:
                logger.debug(f"[Fingerprint:OSHASH] 캐시 히트: {cls._fingerprint_cache[cache_key]} ({os.path.basename(filepath)})")
                return cls._fingerprint_cache[cache_key]

            import struct
            t_start = time.time()
            size = file_stat.st_size
            
            if size < 65536 * 2:
                logger.debug(f"[Fingerprint:OSHASH] 파일 크기가 너무 작아(128KB 미만) 계산을 건너뜁니다: {size} bytes ({os.path.basename(filepath)})")
                return None

            logger.debug(f"[Fingerprint:OSHASH] 시작: {os.path.basename(filepath)} (크기: {size:,} bytes)")

            chunk_size = 65536  # 64KB
            num_uint64 = chunk_size // 8  # 8192
            hash_val = size

            with open(filepath, 'rb') as f:
                head_bytes = f.read(chunk_size)
                if len(head_bytes) == chunk_size:
                    head_ints = struct.unpack(f'<{num_uint64}Q', head_bytes)
                    hash_val = (hash_val + sum(head_ints)) & 0xFFFFFFFFFFFFFFFF

                f.seek(max(0, size - chunk_size), 0)
                tail_bytes = f.read(chunk_size)
                if len(tail_bytes) == chunk_size:
                    tail_ints = struct.unpack(f'<{num_uint64}Q', tail_bytes)
                    hash_val = (hash_val + sum(tail_ints)) & 0xFFFFFFFFFFFFFFFF

            oshash_str = f"{hash_val:016x}"
            cls._fingerprint_cache[cache_key] = oshash_str
            elapsed = time.time() - t_start
            logger.debug(f"[Fingerprint:OSHASH] 계산 완료: {oshash_str} (소요시간: {elapsed:.4f}초)")
            return oshash_str
        except Exception as e:
            logger.error(f"[Fingerprint:OSHASH] 계산 중 오류 발생 ({filepath}): {e}")
            logger.error(traceback.format_exc())
            return None


    @classmethod
    def calculate_phash(cls, filepath: str, ffmpeg_path: str = "ffmpeg") -> str:
        """
        Stash 공식 5x5 Sprite Collage 비디오 pHash 알고리즘 (인메모리 캐시 적용)
        클라우드 마운트 최적화: 25개 지점 고속 키프레임 점프 및 인메모리 캐싱
        """
        if not filepath:
            logger.debug("[Fingerprint:PHASH] 파일 경로가 전달되지 않았습니다.")
            return None

        if not os.path.exists(filepath):
            logger.debug(f"[Fingerprint:PHASH] 파일이 존재하지 않습니다: '{filepath}'")
            return None

        try:
            file_stat = os.stat(filepath)
            cache_key = f"phash_{filepath}_{file_stat.st_mtime}_{file_stat.st_size}"
            if cache_key in cls._fingerprint_cache:
                logger.debug(f"[Fingerprint:PHASH] 캐시 히트: {cls._fingerprint_cache[cache_key]} ({os.path.basename(filepath)})")
                return cls._fingerprint_cache[cache_key]

            import subprocess
            from io import BytesIO
            t_start = time.time()

            logger.debug(f"[Fingerprint:PHASH] 시작: {os.path.basename(filepath)} (FFmpeg: '{ffmpeg_path}')")

            # 1. ffprobe 실행 파일 자동 추론 및 재생 시간 획득
            ffprobe_path = "ffprobe"
            if ffmpeg_path and ffmpeg_path != "ffmpeg":
                bin_dir = os.path.dirname(ffmpeg_path)
                probe_bin = os.path.join(bin_dir, "ffprobe.exe" if os.name == 'nt' else "ffprobe")
                if os.path.exists(probe_bin):
                    ffprobe_path = probe_bin

            probe_cmd = [
                ffprobe_path, "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", filepath
            ]
            res = subprocess.run(probe_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
            duration_str = res.stdout.strip()
            
            if not duration_str:
                logger.warning(f"[Fingerprint:PHASH] ffprobe로 재생 시간을 가져오지 못했습니다. stderr: {res.stderr[:200]}")
                return None

            duration = float(duration_str)
            if duration <= 10.0:
                logger.debug(f"[Fingerprint:PHASH] 영상 길이가 너무 짧아(10초 이하) 건너뜁니다: {duration:.2f}초")
                return None

            # 2. 5% ~ 95% 구간 25개 균등 타임스탬프 계산
            start_time = duration * 0.05
            end_time = duration * 0.95
            sample_count = 25
            interval = (end_time - start_time) / float(sample_count - 1)
            timestamps = [start_time + i * interval for i in range(sample_count)]

            logger.debug(f"[Fingerprint:PHASH] 25개 지점 고속 점프 캡처 시작: {start_time:.1f}s ~ {end_time:.1f}s (총 {duration:.1f}s, 간격: {interval:.1f}s)")

            # 3. 25개 지점 고속 시크(-ss before -i) 및 메모리 파이프 로드
            frames = []
            screenshot_width = 160

            for idx, ts in enumerate(timestamps):
                cmd = [
                    ffmpeg_path, "-y", "-ss", f"{ts:.2f}", "-noaccurate_seek",
                    "-i", filepath, "-vf", f"scale={screenshot_width}:-1",
                    "-frames:v", "1", "-f", "image2", "pipe:1"
                ]
                try:
                    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)
                    if p.returncode == 0 and p.stdout:
                        img = Image.open(BytesIO(p.stdout)).convert('RGB')
                        frames.append(img)
                except Exception as e_f:
                    logger.debug(f"[Fingerprint:PHASH] 프레임 #{idx+1} 캡처 예외 (ts: {ts:.1f}s): {e_f}")

            if not frames:
                logger.warning(f"[Fingerprint:PHASH] 유효한 프레임을 하나도 추출하지 못했습니다: {filepath}")
                return None

            # 프레임 누락 시 마지막 프레임으로 25개 보충
            while len(frames) < sample_count:
                frames.append(frames[-1].copy())
            frames = frames[:sample_count]

            # 4. 5x5 콜라주 (Sprite) 이미지 메모리 합성
            frame_w, frame_h = frames[0].size
            sprite_w = screenshot_width * 5
            sprite_h = frame_h * 5
            sprite_image = Image.new('RGB', (sprite_w, sprite_h))

            for i in range(sample_count):
                c = i % 5
                r = i // 5
                f = frames[i]
                if f.size != (screenshot_width, frame_h):
                    f = f.resize((screenshot_width, frame_h), Image.Resampling.LANCZOS if hasattr(Image, 'Resampling') else Image.ANTIALIAS)
                sprite_image.paste(f, (c * screenshot_width, r * frame_h))
                f.close()

            # 5. 32x32 DCT pHash 연산 (imagehash)
            phash_str = None
            try:
                import imagehash
                phash_val = imagehash.phash(sprite_image)
                phash_str = str(phash_val)
            except ImportError:
                logger.warning("[Fingerprint:PHASH] imagehash 라이브러리가 설치되어 있지 않아 pHash를 계산할 수 없습니다. (pip install imagehash)")
            finally:
                sprite_image.close()

            elapsed = time.time() - t_start
            if phash_str:
                cls._fingerprint_cache[cache_key] = phash_str
            logger.debug(f"[Fingerprint:PHASH] 계산 완료: {phash_str} (소요시간: {elapsed:.2f}초)")
            return phash_str

        except Exception as e:
            logger.error(f"[Fingerprint:PHASH] 계산 중 오류 발생 ({filepath}): {e}")
            logger.error(traceback.format_exc())
            return None


    @classmethod
    def get_video_fingerprints(cls, filepath: str, fp_type: str = "OSHASH", ffmpeg_path: str = "ffmpeg", force_phash: bool = False) -> list:
        """
        지문 방식 설정에 따라 fingerprints 리스트 구성.
        인메모리 캐시를 최우선 조회하며, force_phash가 False일 때는 이미 OSHASH가 있으면 불필요한 pHash 신규 계산을 건너뜀.
        """
        fingerprints = []
        if not filepath or not os.path.exists(filepath):
            return fingerprints

        fp_type_upper = (fp_type or "OSHASH").upper()

        # 1. OSHash 계산/캐시 조회 (초고속)
        oshash = cls.calculate_oshash(filepath)
        if oshash:
            fingerprints.append({"algorithm": "OSHASH", "hash": oshash})

        # 2. pHash 확인: 이미 캐시에 있거나, 명시적으로 pHash를 요구(force_phash=True)한 경우에만 실행
        file_stat = os.stat(filepath)
        phash_cache_key = f"phash_{filepath}_{file_stat.st_mtime}_{file_stat.st_size}"

        if phash_cache_key in cls._fingerprint_cache:
            fingerprints.append({"algorithm": "PHASH", "hash": cls._fingerprint_cache[phash_cache_key]})
        elif force_phash and fp_type_upper in ["PHASH", "BOTH"]:
            phash = cls.calculate_phash(filepath, ffmpeg_path=ffmpeg_path)
            if phash:
                fingerprints.append({"algorithm": "PHASH", "hash": phash})

        return fingerprints

    @classmethod
    def get_video_duration(cls, filepath: str, ffmpeg_path: str = "ffmpeg") -> float:
        """ffprobe를 이용해 로컬 비디오의 총 재생 시간(초 단위 float)을 측정"""
        if not filepath or not os.path.exists(filepath):
            return None
        try:
            import subprocess
            ffprobe_path = "ffprobe"
            if ffmpeg_path and ffmpeg_path != "ffmpeg":
                bin_dir = os.path.dirname(ffmpeg_path)
                probe_bin = os.path.join(bin_dir, "ffprobe.exe" if os.name == 'nt' else "ffprobe")
                if os.path.exists(probe_bin):
                    ffprobe_path = probe_bin

            probe_cmd = [
                ffprobe_path, "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", filepath
            ]
            res = subprocess.run(probe_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
            if res.returncode == 0 and res.stdout.strip():
                dur = float(res.stdout.strip())
                logger.debug(f"[{cls.site_name}] get_video_duration: {dur:.2f}초 ({os.path.basename(filepath)})")
                return dur
        except Exception as e:
            logger.debug(f"[{cls.site_name}] get_video_duration 실패 ({filepath}): {e}")
        return None
