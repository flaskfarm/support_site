# -*- coding: utf-8 -*-
import re
import os
import time
import traceback
from threading import Lock
from lxml import html
from urllib.parse import urljoin, urlencode
from io import BytesIO 
from PIL import Image

from ..entity_av import EntityAVSearch
from ..entity_base import EntityMovie, EntityActor, EntityThumb, EntityExtra, EntityRatings
from ..setup import P, logger
from .site_av_base import SiteAvBase

class SiteFc2com(SiteAvBase):
    site_name = 'fc2com'
    site_char = 'F'
    module_char = 'E'

    site_base_url = 'https://adult.contents.fc2.com'
    default_headers = SiteAvBase.base_default_headers.copy()
    default_headers['Referer'] = site_base_url + "/"

    _dynamic_suffix = "?dref=search_id"
    
    # 캐시 관련
    _page_source_cache = {} # Selenium HTML 소스 캐시
    _search_result_cache = {} # 통합 검색 결과 캐시 {code_part: {'source': str, 'data': any, 'timestamp': float}}
    _cache_lock = Lock()

    CACHE_EXPIRATION_SECONDS = 180
    MAX_CACHE_SIZE = 50


    @classmethod
    def set_config(cls, db):
        super().set_config(db)
        cls.config.update({
            "use_fc2_com": db.get_bool(f"jav_uncensored_{cls.site_name}_use_fc2_com"),

            "use_javten_web": db.get_bool(f"jav_uncensored_{cls.site_name}_use_javten_web"),
            "use_javten_proxy": db.get_bool(f"jav_uncensored_{cls.site_name}_use_javten_proxy"),
            "javten_proxy_url": db.get(f"jav_uncensored_{cls.site_name}_javten_proxy_url"),
            "use_javten_flaresolverr": db.get_bool(f"jav_uncensored_{cls.site_name}_use_javten_flaresolverr"),
            
            "main_image_server_url": db.get("jav_censored_image_server_url"),
            "main_image_mode": db.get("jav_censored_image_mode"),
        })


    @classmethod
    def _get_javten_proxies(cls):
        if cls.config.get('use_javten_proxy'):
            proxy_url = cls.config.get('javten_proxy_url')
            if proxy_url:
                return {"http": proxy_url, "https": proxy_url}
        
        return None


    @classmethod
    def _process_fc2_image_url(cls, url, base_url=None, target_size='original'):
        if not url or not isinstance(url, str):
            return None

        normalized_url = url.strip()
        if normalized_url.startswith('//'):
            normalized_url = 'https:' + normalized_url
        elif base_url and not normalized_url.startswith('http'):
            normalized_url = urljoin(base_url, normalized_url)

        # 썸네일 캐시 서버 주소(contents-thumbnail*.fc2.com/w1280/...)에서 원본 storage CDN 주소 추출
        match_storage = re.search(r'contents-thumbnail\d*\.fc2\.com/(?:w\d+/)?(?:https?://)?(storage\d*\.contents\.fc2\.com/.*)', normalized_url, re.IGNORECASE)
        if match_storage:
            cdn_path = match_storage.group(1)
            original_cdn_url = f"https://{cdn_path.lstrip('/')}"

            if not target_size or target_size == 'original':
                return original_cdn_url

            return f"https://contents-thumbnail2.fc2.com/{target_size}/{cdn_path}"

        # 원본 storage CDN 주소에서 썸네일 캐시 주소 상호 변환
        match_raw_storage = re.search(r'^(?:https?://)?(storage\d*\.contents\.fc2\.com/.*)', normalized_url, re.IGNORECASE)
        if match_raw_storage:
            cdn_path = match_raw_storage.group(1)
            if not target_size or target_size == 'original':
                return f"https://{cdn_path.lstrip('/')}"
            return f"https://contents-thumbnail2.fc2.com/{target_size}/{cdn_path}"

        # 기타 contents-thumbnail 포맷 처리
        if 'contents-thumbnail' in normalized_url:
            if target_size == 'original':
                match_generic = re.search(r'contents-thumbnail\d*\.fc2\.com/w\d+/(.*)', normalized_url, re.IGNORECASE)
                if match_generic:
                    inner_path = match_generic.group(1).lstrip('/')
                    if not inner_path.startswith('http'):
                        inner_path = 'https://' + inner_path
                    return inner_path
            elif target_size:
                return re.sub(r'/w\d+/', f'/{target_size}/', normalized_url)

        return normalized_url


    @classmethod
    def _get_javten_image_url(cls, db_data, img_type, target_size='w1280'):
        if not cls.config.get('use_javten_image_server'):
            return cls._process_fc2_image_url(db_data.get(f"{img_type}_url"), target_size=target_size)

        local_root = cls.config.get('javten_local_image_path')
        rel_path_key = f"{img_type}_relative_path"
        
        if db_data.get(rel_path_key) and local_root:
            rel_path = db_data[rel_path_key].strip('/')
            local_path = os.path.join(local_root, rel_path)
            if os.path.exists(local_path):
                web_url_base = cls.config.get('javten_local_image_url')
                if web_url_base: return f"{web_url_base.rstrip('/')}/{rel_path}"
                main_url_base = cls.config.get('main_image_server_url')
                if main_url_base and cls.config.get('main_image_mode') == 'image_server':
                    return f"{main_url_base.rstrip('/')}/javten/{rel_path}"
                return local_path 

        return cls._process_fc2_image_url(db_data.get(f"{img_type}_url"), target_size=target_size)


    # 이미지 유효성 검사
    @classmethod
    def _check_image_validity(cls, url):
        if not url:
            return False
        try:
            res = cls.get_response(url, method='HEAD', timeout=4, allow_redirects=True)
            if not res or res.status_code != 200:
                res = cls.get_response(url, method='GET', stream=True, timeout=4, allow_redirects=True)

            if not res or res.status_code != 200:
                return False
            if 'error.fc2.com' in res.url or 'noimage' in res.url:
                return False

            content_type = res.headers.get('Content-Type', '').lower()
            if content_type and not content_type.startswith('image/') and content_type != 'binary/octet-stream':
                return False

            return True
        except Exception as e:
            logger.debug(f"[{cls.site_name}] Image validity check exception for {url}: {e}")
            return False


    @classmethod
    def _resolve_fc2_image_url(cls, raw_url, base_url=None, check_valid=True):
        """
        FC2 이미지의 원본 storage CDN 주소를 우선 시도하고,
        접속 불가 시 썸네일 캐시 서버 주소(w1280)로 안전하게 폴백합니다.
        """
        if not raw_url or not isinstance(raw_url, str):
            return None

        raw_url_clean = raw_url.strip()
        if not raw_url_clean:
            return None

        original_cdn_url = cls._process_fc2_image_url(raw_url_clean, base_url=base_url, target_size='original')
        thumbnail_fallback_url = cls._process_fc2_image_url(raw_url_clean, base_url=base_url, target_size='w1280')

        if not original_cdn_url:
            return thumbnail_fallback_url or raw_url_clean

        # 썸네일 캐시 래퍼가 없는 독립 URL인 경우 그대로 반환
        if original_cdn_url == thumbnail_fallback_url:
            return original_cdn_url

        if check_valid:
            if cls._check_image_validity(original_cdn_url):
                return original_cdn_url
            else:
                logger.debug(f"[{cls.site_name}] 원본 CDN 접근 불가({original_cdn_url}) ➔ 썸네일 캐시 주소로 안전 폴백: {thumbnail_fallback_url}")
                return thumbnail_fallback_url

        return original_cdn_url


    @classmethod
    def _fetch_video_api_info(cls, content_id):
        api_url = f"https://adult.contents.fc2.com/api/v2/videos/{content_id}/sample"
        
        headers = cls.default_headers.copy()
        headers['Referer'] = f"https://adult.contents.fc2.com/article/{content_id}/"
        headers['Cookie'] = 'wei6H=1; GDPRCHECK=true'
        
        info = {'poster': None, 'video': None}
        max_attempts = 3
        
        for attempt in range(max_attempts):
            try:
                res = cls.get_response_cffi(api_url, headers=headers)
                if res and res.status_code == 200:
                    data = res.json()
                    if data.get('poster_image_path'):
                        info['poster'] = cls._process_fc2_image_url(data['poster_image_path'], target_size='original')
                    if data.get('path'):
                        info['video'] = cls._process_fc2_image_url(data['path'], target_size=None)
                    break
                elif attempt < max_attempts - 1:
                    time.sleep(1.5)
            except Exception as e:
                if attempt < max_attempts - 1:
                    time.sleep(1.5)
                else:
                    logger.debug(f"[{cls.site_name}] Video API fetch failed after {max_attempts} attempts: {e}")
            
        return info


    @classmethod
    def _fetch_fc2_embed_info(cls, embed_url):
        if not embed_url: return None
        match_id = re.search(r'/embed/(\d+)', embed_url)
        if not match_id: return None
        
        # 공통 API 메서드 호출
        return cls._fetch_video_api_info(match_id.group(1))


    @staticmethod
    def _extract_description_text(element):
        # text_content() includes script/style bodies; remove them before flattening.
        # Work on a copy so other metadata/image selectors can still use the page.
        from copy import deepcopy

        style_tokens = re.compile(r'''(/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\\.|[();])''', re.DOTALL)
        importance = re.compile(r'!\s*important\s*$')
        outside = {'block', 'inline', 'run-in'}
        inside = {'flow', 'flow-root', 'table', 'flex', 'grid', 'ruby'}
        single_values = outside | inside | set((
            'none contents list-item inline-block inline-table inline-flex inline-grid '
            'table-row-group table-header-group table-footer-group table-row table-cell '
            'table-column-group table-column table-caption ruby-base ruby-text '
            'ruby-base-container ruby-text-container inherit initial unset revert revert-layer '
            '-webkit-box -webkit-inline-box'
        ).split())

        def hidden(style):
            depth = 0
            declaration = []
            display, important = None, False
            for token in style_tokens.split(style + ';'):
                if token == ';' and depth == 0:
                    prop, _, value = ''.join(declaration).partition(':')
                    declaration.clear()
                    if prop.strip().lower() != 'display':
                        continue
                    value = value.lower()
                    priority = bool(importance.search(value))
                    if important and not priority:
                        continue
                    value = importance.sub('', value).strip()
                    words = value.split()
                    keywords = set(words)
                    multi = (len(words) == len(keywords) > 1 and keywords <= outside | inside | {'list-item'}
                             and len(keywords & outside) <= 1 and len(keywords & inside) <= 1
                             and ('list-item' not in keywords or keywords & inside <= {'flow', 'flow-root'}))
                    if value in single_values or multi or value.startswith('var('):
                        display, important = value, priority
                else:
                    if token == '(':
                        depth += 1
                    elif token == ')' and depth:
                        depth -= 1
                    declaration.append(' ' if token.startswith('/*') else token)
            return display == 'none'

        if hidden(element.get('style', '')):
            return ''
        content = deepcopy(element)
        for node in content.xpath('.//script | .//style | .//iframe | .//noscript | .//template'):
            node.drop_tree()
        for node in content.xpath('.//*[@style]'):
            if hidden(node.get('style')):
                node.drop_tree()
        return content.text_content().strip()

    @classmethod
    def _get_javten_web_content(cls, code_part):
        """Javten.com에서 품번으로 검색하고 상세 정보를 파싱합니다."""
        if not cls.config.get('use_javten_web'): return None

        search_url = f"https://javten.com/search?kw={code_part}"
        proxies = cls._get_javten_proxies()

        javten_proxy_url = cls.config.get('javten_proxy_url') if cls.config.get('use_javten_proxy') else (cls.config.get('proxy_url') if cls.config.get('use_proxy') else None)
        use_fs = cls.config.get('use_javten_flaresolverr')

        detail_url = None
        tree = None

        def is_detail_url(url):
            return bool(re.search(r'/video/[^?#]*id' + re.escape(str(code_part)) + r'(?!\d)', str(url or '')))

        try:
            if use_fs:
                logger.debug(f"[{cls.site_name}] FlareSolverr is enabled for Javten. Requesting: {search_url}")
                search_tree, _, solution_url = cls._get_page_content_flaresolverr(search_url, proxy_url=javten_proxy_url, return_solution_url=True)
                if search_tree is not None and solution_url:
                    if is_detail_url(solution_url):
                        detail_url = solution_url
                        tree = search_tree
                    else:
                        for item in search_tree.xpath('//div[contains(@class, "padding-item")]'):
                            title_el = item.xpath('.//h4[contains(@class, "card-title")]')
                            if title_el and code_part in title_el[0].text_content():
                                link_el = item.xpath('.//a[contains(@class, "stretched-link")]/@href')
                                if link_el:
                                    candidate_url = urljoin("https://javten.com", link_el[0])
                                    if not is_detail_url(candidate_url):
                                        continue
                                    tree_detail, _, final_url = cls._get_page_content_flaresolverr(candidate_url, proxy_url=javten_proxy_url, return_solution_url=True)
                                    if tree_detail is not None and is_detail_url(final_url):
                                        detail_url = final_url
                                        tree = tree_detail
                                    break
            else:
                res = cls.get_response_cffi(search_url, allow_redirects=True, proxies=proxies)
                if not res or res.status_code != 200:
                    return None

                if is_detail_url(res.url):
                    detail_url = res.url
                    tree = html.fromstring(res.text)
                else:
                    temp_tree = html.fromstring(res.text)
                    for item in temp_tree.xpath('//div[contains(@class, "padding-item")]'):
                        title_el = item.xpath('.//h4[contains(@class, "card-title")]')
                        if title_el and code_part in title_el[0].text_content():
                            link_el = item.xpath('.//a[contains(@class, "stretched-link")]/@href')
                            if link_el:
                                candidate_url = urljoin("https://javten.com", link_el[0])
                                if not is_detail_url(candidate_url):
                                    continue
                                res_detail = cls.get_response_cffi(candidate_url, proxies=proxies)
                                if res_detail and res_detail.status_code == 200 and is_detail_url(res_detail.url):
                                    detail_url = res_detail.url
                                    tree = html.fromstring(res_detail.text)
                                break
        except Exception as e:
            logger.error(f"[{cls.site_name}] Javten Web Search Error: {e}")
            return None

        if tree is None or not detail_url:
            logger.debug(f"[{cls.site_name} - Javten] 작품 상세 검색 결과 없음: {code_part}")
            return None
        if any(re.match(r'^探す\s*[:：]', node.text_content().strip()) for node in tree.xpath('//h5')):
            logger.debug(f"[{cls.site_name} - Javten] 검색 화면만 반환되어 매칭 제외: {code_part}")
            return None

        ret = {'source': 'javten_web', 'detail_url': detail_url}
        try:
            # 제목 (og:title 우선 -> description 폴백)
            raw_title = ""
            og_titles = tree.xpath('//meta[@property="og:title"]/@content')
            if og_titles and og_titles[0].strip():
                raw_title = re.sub(r'^\[FC2-PPV-\d+\]\s*', '', og_titles[0].strip(), flags=re.IGNORECASE)

            # 메타 설명문 파싱 (판매자, 재생시간, 폴백 제목)
            meta_desc = tree.xpath('//meta[@name="description"]/@content | //meta[@property="og:description"]/@content')
            if meta_desc and meta_desc[0].strip():
                desc_text = meta_desc[0].strip()
                parts = [p.strip() for p in desc_text.split('|')]

                if not raw_title and len(parts) > 1:
                    raw_title = parts[1]

                for p_item in parts:
                    if p_item.startswith('By '):
                        ret['seller'] = p_item.replace('By ', '').strip()
                    time_match = re.search(r'\b(\d{1,2}):(\d{2}):(\d{2})\b', p_item)
                    if time_match:
                        h_val, m_val = int(time_match.group(1)), int(time_match.group(2))
                        ret['runtime'] = h_val * 60 + m_val

            if not raw_title or re.fullmatch(r'(?:Javten(?:\.com)?|探す\s*[:：].*)', raw_title, flags=re.IGNORECASE):
                logger.debug(f"[{cls.site_name} - Javten] 작품 제목 없는 페이지 매칭 제외: {code_part}")
                return None
            ret['tagline'] = raw_title

            # 출시일 및 연도 추출 (videos:published_time, published_time, release_date)
            date_candidates = tree.xpath('//meta[contains(@property, "published_time") or contains(@name, "published_time") or contains(@property, "release_date")]/@content')
            parsed_release_date = None
            for dc in date_candidates:
                dm = re.search(r'(\d{4})[-/](\d{2})[-/](\d{2})', dc)
                if dm:
                    y_num = int(dm.group(1))
                    if 1990 <= y_num <= 2035:
                        parsed_release_date = f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}"
                        ret['release_date'] = parsed_release_date
                        ret['year'] = y_num
                        break

            # 장르 (Keywords)
            meta_keys = tree.xpath('//meta[@name="keywords"]/@content')
            if meta_keys and meta_keys[0].strip():
                ret['genres'] = [g.strip() for g in meta_keys[0].split(',') if g.strip()]

            # 대표 이미지 (og:image 다중 수집 및 원본 CDN 주소 채택)
            landscape_url = None
            og_images = tree.xpath('//meta[@property="og:image"]/@content')
            for og_img in og_images:
                clean_img = og_img.strip()
                if clean_img and clean_img.startswith('http'):
                    resolved_url = cls._process_fc2_image_url(clean_img, target_size='original')
                    if resolved_url:
                        landscape_url = resolved_url
                        break

            # Iframe 임베드 정보 (동영상 트레일러 및 보조 이미지)
            iframe_el = tree.xpath('//div[contains(@class, "card-img-top")]//iframe/@src | //div[contains(@class, "card-img-top")]//iframe/@data-src')
            if iframe_el:
                embed_info = cls._fetch_fc2_embed_info(iframe_el[0])
                if embed_info:
                    if not landscape_url and embed_info.get('poster'):
                        landscape_url = embed_info['poster']
                    if embed_info.get('video'):
                        ret['trailer_url'] = embed_info['video']

            if not landscape_url:
                body_imgs = tree.xpath('//div[contains(@class, "card-img-top")]//img/@src | //div[contains(@class, "card-img-top")]//img/@data-src')
                for bi in body_imgs:
                    clean_bi = cls._process_fc2_image_url(bi.strip(), target_size='original')
                    if clean_bi and clean_bi.startswith('http'):
                        landscape_url = clean_bi
                        break

            if landscape_url:
                ret['landscape_url'] = landscape_url

            # 샘플 갤러리 이미지 (Fancybox)
            gallery_el = tree.xpath('//a[@data-fancybox="gallery"]/@href')
            if gallery_el:
                clean_sample = cls._process_fc2_image_url(gallery_el[0].strip(), target_size='original')
                if clean_sample and clean_sample.startswith('http'):
                    ret['sample_url'] = clean_sample

            # 줄거리 본문
            plot_divs = tree.xpath('//div[contains(@class, "col") and contains(@class, "des")]')
            if plot_divs:
                raw_plot = cls._extract_description_text(plot_divs[0])
                ret['plot'] = cls.A_P(raw_plot)

            return ret

        except Exception as e:
            logger.error(f"[{cls.site_name}] Javten Web Parse Error: {e}")
            logger.error(traceback.format_exc())
            return None


    @classmethod
    def _valid_official_product(cls, tree, code_part):
        if tree is None or tree.xpath('//div[contains(@class, "items_notfound_header")]'):
            return False
        headers = tree.xpath('//div[contains(@class, "items_article_headerInfo")]//h3')
        if not headers or not ''.join(headers[0].itertext()).strip():
            return False
        # Identity metadata is optional; if present it must describe the
        # requested product, not a redirect/cached page for another article.
        urls = tree.xpath('//meta[@property="og:url"]/@content | //link[@rel="canonical"]/@href')
        ids = [match.group(1) for url in urls for match in [re.search(r'/article/(\d+)', url)] if match]
        return not ids or all(value == str(code_part) for value in ids)

    @classmethod
    def search(cls, keyword, manual=False):
        match = re.search(r'(\d{6,7})', keyword)
        if not match: return {'ret': 'success', 'data': []}
        code_part = match.group(1)
        
        item = None
        cache_source = None
        cache_data = None

        # 공식 사이트 검색
        if cls.config.get('use_fc2_com'):
            try:
                search_url = f'{cls.site_base_url}/article/{code_part}/{cls._dynamic_suffix}'
                
                cookies = {'wei6H': '1', 'GDPRCHECK': 'true'}
                res = cls.get_response_cffi(search_url, cookies=cookies)
                
                tree = None
                page_source_text = None

                if res and res.status_code == 200:
                    page_source_text = res.text
                    tree = html.fromstring(page_source_text)

                if cls._valid_official_product(tree, code_part):
                    # 캐시 저장
                    if page_source_text:
                        with cls._cache_lock:
                            cls._page_source_cache[code_part] = (page_source_text, time.time())
                            cache_source = 'official'
                            cache_data = True

                    item = EntityAVSearch(cls.site_name)
                    item.code = cls.module_char + cls.site_char + code_part
                    item.ui_code = cls._parse_ui_code_uncensored(keyword)
                    if not item.ui_code or 'FC2' not in item.ui_code.upper(): item.ui_code = f'FC2-{code_part}'
                    
                    # 메타 태그 파싱
                    head_meta = {}
                    for meta in tree.xpath('//meta'):
                        name = meta.get('name') or meta.get('property')
                        content = meta.get('content')
                        if name and content: head_meta[name] = content

                    # Title
                    raw_title_candidate = ""
                    
                    # 1. head > title
                    if title_tags := tree.xpath('//title/text()'):
                        raw_title_candidate = title_tags[0]
                    
                    # 2. meta og:title (Fallback 1)
                    if not raw_title_candidate:
                        if og_titles := tree.xpath('//meta[@property="og:title"]/@content'):
                            raw_title_candidate = og_titles[0]

                    # 3. body h3 (Fallback 2)
                    if not raw_title_candidate:
                        if h3_nodes := tree.xpath('//div[contains(@class, "items_article_headerInfo")]/h3'):
                            raw_title_candidate = cls._extract_fc2com_title(h3_nodes[0])

                    # 공통 정제 로직
                    if raw_title_candidate:
                        # 1. 품번(FC2-PPV-xxxx) 제거 (대소문자 무시)
                        raw_title_candidate = re.sub(r'^FC2-PPV-\d+\s+', '', raw_title_candidate, flags=re.IGNORECASE)
                        # 2. 사이트명(| FC2...) 제거
                        raw_title_candidate = raw_title_candidate.split('|')[0].strip()
                        
                        item.title = raw_title_candidate
                    else:
                        item.title = item.ui_code

                    # Year
                    date_xpath = '//p[contains(text(), "Sale Day") or contains(text(), "販売日")]/text()'
                    if date_text := tree.xpath(date_xpath):
                        if match_date := re.search(r'(\d{4})[./-](\d{2})[./-](\d{2})', date_text[0]):
                            item.year = int(match_date.group(1))
                    else:
                        item.year = 1900

                    # Image (og:image 우선 -> 없으면 본문 파싱)
                    if 'og:image' in head_meta:
                        # og:image는 보통 원본 CDN 주소임. Search용이라도 고화질 사용해도 무방 (또는 w360으로 변환 시도)
                        # _process_fc2_image_url이 storage URL은 리사이징 안하고 원본 반환하므로 OK
                        item.image_url = cls._process_fc2_image_url(head_meta['og:image'], target_size='w360')
                    elif img_src := tree.xpath('//div[contains(@class, "items_article_MainitemThumb")]//img/@src | //div[contains(@class, "items_article_MainitemThumb")]//img/@data-src'):
                        item.image_url = cls._process_fc2_image_url(img_src[0], base_url=search_url, target_size='w360')
                    
                    item.score = 100
                    logger.debug(f"[{cls.site_name} - Official] Search Success: {item.ui_code}")
            except Exception as e:
                logger.error(f"[{cls.site_name} - Official] Search Exception: {e}")

        # Javten Web 검색 (FC2 실패 시)
        if not item:
            web_data = cls._get_javten_web_content(code_part)
            if web_data:
                cache_source = 'web'
                cache_data = web_data

                item = EntityAVSearch(cls.site_name)
                item.code = cls.module_char + cls.site_char + code_part
                item.ui_code = f'FC2-{code_part}'
                item.score = 100
                item.title = web_data.get('tagline') or item.ui_code

                if web_data.get('year'):
                    item.year = int(web_data['year'])
                elif web_data.get('release_date'):
                    try:
                        item.year = int(web_data['release_date'][:4])
                    except Exception:
                        item.year = 1900
                else:
                    item.year = 1900

                if web_data.get('landscape_url'):
                    item.image_url = cls._process_fc2_image_url(web_data['landscape_url'], target_size='w1280')

                logger.debug(f"[{cls.site_name} - Javten] Search Success: {item.ui_code} (Year: {item.year})")

        # 통합 캐시 저장
        if item and cache_source:
            with cls._cache_lock:
                # 1. 만료된 항목 제거
                now = time.time()
                keys_to_delete = [k for k, v in cls._search_result_cache.items() if now - v['timestamp'] > cls.CACHE_EXPIRATION_SECONDS]
                for k in keys_to_delete:
                    del cls._search_result_cache[k]
                    if k in cls._page_source_cache: del cls._page_source_cache[k]
                
                # 2. 그래도 많으면 전체 초기화 (안전장치)
                if len(cls._search_result_cache) > cls.MAX_CACHE_SIZE:
                    cls._search_result_cache.clear()
                    cls._page_source_cache.clear()
                
                # 3. 저장
                cls._search_result_cache[code_part] = {
                    'source': cache_source,
                    'data': cache_data,
                    'timestamp': time.time()
                }
            logger.debug(f"[{cls.site_name}] Search result cached for '{code_part}' (Source: {cache_source})")

        if item:
            if manual: item.title_ko = item.title
            # 원격 URL이고 Proxy 사용 시 변환
            if manual and cls.config.get('use_proxy') and item.image_url and item.image_url.startswith('http') and 'fc2.com' in item.image_url:
                item.image_url = cls.make_image_url(item.image_url)
            return {'ret': 'success', 'data': [item.as_dict()]}

        return {'ret': 'no_match', 'data': []}


    @classmethod
    def info(cls, code, extra_opts=None, **kwargs):
        opts = dict(extra_opts or {})
        opts.update(kwargs)

        try:
            entity_obj = cls.__info(code, extra_opts=opts)
            if entity_obj:
                entity_result_val_final = entity_obj.as_dict()
                if hasattr(entity_obj, 'original') and entity_obj.original:
                    entity_result_val_final['original'] = entity_obj.original
                if hasattr(entity_obj, 'extra_info') and entity_obj.extra_info:
                    entity_result_val_final['extra_info'] = entity_obj.extra_info
                return {'ret': 'success', 'data': entity_result_val_final}
            return {'ret': 'error', 'data': f"Failed to get {cls.site_name} info for {code}"}
        except Exception as e:
            logger.exception(f"[{cls.site_name}] Info Exception: {e}")
            return {'ret': 'exception', 'data': str(e)}


    @classmethod
    def __info(cls, code, extra_opts=None, **kwargs):
        opts = dict(extra_opts or {})
        opts.update(kwargs)

        skip_trans = opts.get('skip_trans', False)
        is_validating = opts.get('is_validating', False)
        is_rescued = opts.get('is_rescued', False)

        code_part = code[len(cls.module_char) + len(cls.site_char):]
        
        entity = EntityMovie(cls.site_name, code)

        entity.country = ['일본']; entity.mpaa = '청소년 관람불가'
        entity.thumb = []; entity.fanart = []; entity.extras = []; entity.tag = []; entity.genre = []
        entity.original = {}
        entity.ui_code = f'FC2-{code_part}'
        entity.title = entity.originaltitle = entity.sorttitle = entity.ui_code.upper()
        entity.label = "FC2"

        raw_image_urls = {'poster': None, 'pl': None, 'arts': []}
        local_pl_path_for_crop = None
        is_data_found = False
        
        # 캐시 확인 및 우선순위 결정
        cached_source = None
        cached_data = None
        
        with cls._cache_lock:
            if code_part in cls._search_result_cache:
                cache_entry = cls._search_result_cache[code_part]
                if (time.time() - cache_entry['timestamp']) < cls.CACHE_EXPIRATION_SECONDS:
                    cached_source = cache_entry['source']
                    cached_data = cache_entry['data']
                    logger.debug(f"[{cls.site_name}] Info: Using search cache for '{code_part}' (Source: {cached_source})")

        # 공식 사이트 조회 (cffi)
        should_try_official = (cached_source == 'official') or (not cached_source and cls.config.get('use_fc2_com'))
        
        if should_try_official:
            tree = None

            # 페이지 소스 캐시 확인
            with cls._cache_lock:
                if code_part in cls._page_source_cache:
                    cached_page, timestamp = cls._page_source_cache[code_part]
                    if (time.time() - timestamp) < cls.CACHE_EXPIRATION_SECONDS:
                        candidate_tree = html.fromstring(cached_page)
                        if cls._valid_official_product(candidate_tree, code_part):
                            tree = candidate_tree
                        else:
                            del cls._page_source_cache[code_part]
                        # del cls._page_source_cache[code_part] # 캐시 유지
                    else:
                        del cls._page_source_cache[code_part]

            # 캐시 없으면 웹 요청
            if tree is None:
                try:
                    info_url = f'{cls.site_base_url}/article/{code_part}/{cls._dynamic_suffix}'
                    tree = cls.get_tree(info_url)
                except Exception as e:
                    logger.error(f"[{cls.site_name}] Info CFFI Exception: {e}")

            # 정상 페이지 확인
            if cls._valid_official_product(tree, code_part):
                is_data_found = True
                logger.debug(f"[{cls.site_name} - Official] Info Found: {code_part}")
                
                entity.extra_info['info_url'] = f"{cls.site_base_url}/article/{code_part}/"

                # 메타 태그 파싱
                head_meta = {}
                for meta in tree.xpath('//meta'):
                    name = meta.get('name') or meta.get('property')
                    content = meta.get('content')
                    if name and content: head_meta[name] = content

                # Title
                raw_title_candidate = ""
                # head > title
                if title_tags := tree.xpath('//title/text()'):
                    raw_title_candidate = title_tags[0]
                # meta og:title
                if not raw_title_candidate:
                    raw_title_candidate = head_meta.get('og:title', "")
                # body h3
                if not raw_title_candidate:
                    if h3_nodes := tree.xpath('//div[contains(@class, "items_article_headerInfo")]/h3'):
                        raw_title_candidate = cls._extract_fc2com_title(h3_nodes[0])

                if raw_title_candidate:
                    raw_title_candidate = re.sub(r'^FC2-PPV-\d+\s+', '', raw_title_candidate, flags=re.IGNORECASE)
                    raw_title_candidate = raw_title_candidate.split('|')[0].strip()
                
                final_title = raw_title_candidate or entity.ui_code
                cleaned_text = cls.A_P(final_title)
                entity.original['tagline'] = cleaned_text
                if skip_trans:
                    entity.tagline = cleaned_text
                else:
                    cls.queue_translation(entity, 'tagline', cleaned_text)

                # Plot
                plot_text = head_meta.get('description') or head_meta.get('og:description')
                
                if not plot_text:
                    if plot_el := tree.xpath('//div[contains(@class, "items_article_Contents")]'):
                        plot_text = cls._extract_description_text(plot_el[0])
                
                if plot_text:
                    # Plot 맨 앞의 품번 제거 (FC2-PPV-xxxx)
                    plot_text = re.sub(r'^FC2-PPV-\d+\s*', '', plot_text, flags=re.IGNORECASE).strip()

                    entity.original['plot'] = cls.A_P(plot_text)
                    if skip_trans:
                        entity.plot = entity.original['plot']
                    else:
                        cls.queue_translation(entity, 'plot', entity.original['plot'])
                else:
                    entity.original['plot'] = ''
                    entity.plot = ''

                # Date
                date_nodes = tree.xpath('//p[contains(., "Sale Day") or contains(., "販売日")]//text() | //div[contains(@class, "items_article_headerInfo")]//text()')
                matched_premiered = None
                for dt_str in date_nodes:
                    if match_date := re.search(r'(\d{4})[./-](\d{2})[./-](\d{2})', dt_str):
                        matched_premiered = f"{match_date.group(1)}-{match_date.group(2)}-{match_date.group(3)}"
                        entity.premiered = matched_premiered
                        entity.year = int(match_date.group(1))
                        break

                if not matched_premiered:
                    entity.year = 1900

                # Seller / Studio (users, profile 링크 및 헤더 영역 포괄 탐색)
                seller_nodes = tree.xpath('//a[contains(@href, "/users/") or contains(@href, "/profile/")]/text() | //div[contains(@class, "items_article_headerInfo")]//a[contains(@href, "user")]/text()')
                if seller_nodes:
                    val = seller_nodes[0].strip()
                    entity.original['studio'] = val; entity.studio = val
                    entity.original['director'] = val; entity.director = val

                # Genre
                if 'genre' not in entity.original: entity.original['genre'] = []
                for genre_name in tree.xpath('//section[contains(@class, "items_article_TagArea")]//a'):
                    g = genre_name.text_content().strip()
                    if g:
                        entity.original['genre'].append(g)
                        entity.genre.append(cls.get_translated_tag(g))

                # Image (PL)
                pl_candidate_raw = None

                # og:image 우선 -> 없으면 본문
                if 'og:image' in head_meta:
                    pl_candidate_raw = head_meta['og:image']
                elif poster_src := tree.xpath('//div[contains(@class, "items_article_MainitemThumb")]//img/@src | //div[contains(@class, "items_article_MainitemThumb")]//img/@data-src'):
                    pl_candidate_raw = poster_src[0]

                if pl_candidate_raw:
                    raw_image_urls['pl'] = cls._resolve_fc2_image_url(pl_candidate_raw, base_url=cls.site_base_url, check_valid=True)

                # Arts (Gallery)
                for href in tree.xpath('//a[@data-fancybox="gallery"]/@href') or tree.xpath('//section[contains(@class, "items_article_SampleImages")]//a/@href'):
                    art_url = cls._resolve_fc2_image_url(href, base_url=cls.site_base_url, check_valid=False)
                    if art_url:
                        raw_image_urls['arts'].append(art_url)

                # Trailer 및 Video API 포스터 연동
                video_info = cls._fetch_video_api_info(code_part)
                if video_info:
                    # HTML에서 PL 이미지를 못 찾았거나 유효하지 않은 경우, Video API의 고화질 포스터를 최우선 대체
                    if not raw_image_urls.get('pl') and video_info.get('poster'):
                        raw_image_urls['pl'] = video_info['poster']
                        logger.debug(f"[{cls.site_name}] Video API 포스터를 PL로 채택: {raw_image_urls['pl']}")

                    if cls.config.get('use_extras') and video_info.get('video'):
                        raw_sample_url = video_info['video']
                        if not hasattr(entity, 'original') or entity.original is None:
                            entity.original = {}
                        entity.original['extras'] = [{
                            'content_url': raw_sample_url,
                            'content_type': 'trailer'
                        }]

                        logger.debug(f"[{cls.site_name}] Trailer (API): {raw_sample_url}")
                        if url := cls.make_video_url(raw_sample_url):
                            entity.extras.append(EntityExtra("trailer", entity.tagline or entity.ui_code, "mp4", url))

        # Javten Web 조회
        should_try_web = (cached_source == 'web') or (not is_data_found and not cached_source and cls.config.get('use_javten_web'))
        
        if not is_data_found and should_try_web:
            javten_web_data = cached_data if cached_source == 'web' else cls._get_javten_web_content(code_part)
            
            if javten_web_data:
                logger.debug(f"[{cls.site_name} - Javten] Info Found: {code_part}")
                is_data_found = True
                
                entity.extra_info['info_url'] = javten_web_data.get('detail_url') or f"https://javten.com/search?kw={code_part}"

                if javten_web_data.get('tagline'):
                    val = cls.A_P(javten_web_data['tagline'])
                    entity.original['tagline'] = val
                    if skip_trans:
                        entity.tagline = val
                    else:
                        cls.queue_translation(entity, 'tagline', val)

                if javten_web_data.get('plot'):
                    raw_plot = javten_web_data['plot']
                    raw_plot = re.sub(r'^FC2-PPV-\d+\s*', '', raw_plot, flags=re.IGNORECASE).strip()
                    val = cls.A_P(raw_plot)
                    entity.original['plot'] = val
                    if skip_trans:
                        entity.plot = val
                    else:
                        cls.queue_translation(entity, 'plot', val)

                if javten_web_data.get('seller'):
                    val = javten_web_data['seller']
                    entity.director = val
                    entity.studio = val
                    entity.original['studio'] = val
                    if val not in entity.tag:
                        entity.tag.append(val)

                if javten_web_data.get('runtime'):
                    entity.runtime = int(javten_web_data['runtime'])

                if javten_web_data.get('genres'):
                    if 'genre' not in entity.original:
                        entity.original['genre'] = []
                    for g in javten_web_data['genres']:
                        entity.original['genre'].append(g)
                        trans_genre = cls.get_translated_tag(g)
                        if trans_genre and trans_genre not in entity.genre:
                            entity.genre.append(trans_genre)

                entity.year = 1900
                if javten_web_data.get('release_date'):
                    entity.premiered = javten_web_data['release_date']
                    try:
                        entity.year = int(entity.premiered[:4])
                    except Exception:
                        pass
                elif javten_web_data.get('year'):
                    entity.year = int(javten_web_data['year'])

                raw_image_urls['pl'] = javten_web_data.get('landscape_url')
                if javten_web_data.get('sample_url'):
                    raw_image_urls['arts'].append(javten_web_data['sample_url'])

                if cls.config['use_extras']:
                    trailer_url = javten_web_data.get('trailer_url')
                    if trailer_url:
                        if not hasattr(entity, 'original') or entity.original is None:
                            entity.original = {}
                        entity.original['extras'] = [{
                            'content_url': trailer_url,
                            'content_type': 'trailer'
                        }]
                        if url := cls.make_video_url(trailer_url):
                            entity.extras.append(EntityExtra("trailer", entity.tagline or entity.ui_code, "mp4", url))

        # 공통 이미지 처리 (오리지널 확인 + 스마트 크롭)
        if is_data_found:
            entity.tag.append('FC2')
            
            # PL 이미지 오리지널 URL 검증
            if raw_image_urls['pl'] and raw_image_urls['pl'].startswith('http'):
                base_pl_url = raw_image_urls['pl']
                original_pl_url = cls._process_fc2_image_url(base_pl_url, target_size='original')
                if original_pl_url != base_pl_url:
                    try:
                        res = cls.get_response(original_pl_url, method='HEAD', timeout=3)
                        if res and res.status_code == 200:
                            raw_image_urls['pl'] = original_pl_url
                    except: pass

            # 스마트 크롭 (PL -> Poster)
            if cls.config.get('use_smart_crop') and raw_image_urls['pl'] and not raw_image_urls['poster']:
                try:
                    img_pl = None
                    if local_pl_path_for_crop: 
                        img_pl = Image.open(local_pl_path_for_crop)
                    else: 
                        for attempt in range(3):
                            try:
                                res_pl = cls.get_response(raw_image_urls['pl'], stream=True, timeout=10)
                                if res_pl and res_pl.status_code == 200:
                                    img_pl = Image.open(BytesIO(res_pl.content))
                                    break
                            except Exception as e_pl_net:
                                logger.debug(f"[{cls.site_name}] 스마트 크롭 PL 다운로드 재시도 ({attempt + 1}/3): {e_pl_net}")
                            time.sleep(1.0)
                    
                    if img_pl:
                        cropped = cls._smart_crop_image(img_pl)
                        if cropped:
                            if temp_path := cls.save_pil_to_temp(cropped):
                                raw_image_urls['poster'] = temp_path
                                logger.debug(f"[{cls.site_name}] Smart Crop success.")
                except Exception as e:
                    logger.error(f"[{cls.site_name}] Smart Crop Error: {e}")

            entity.original['thumb'] = {
                'poster': '',
                'landscape': raw_image_urls.get('pl') or ''
            }

            try:
                image_request = (raw_image_urls, None, dict(opts))
            except Exception as e:
                logger.exception(f"[{cls.site_name}] Error during image processing delegation for {code}: {e}")

            if 'image_request' in locals():
                try:
                    entity = cls.process_image_data(entity, image_request[0], image_request[1], extra_opts=image_request[2])
                except Exception:
                    logger.exception("[%s] 이미지 처리 위임 실패: %s", cls.site_name, code)

            has_image = bool(entity.thumb) or bool(entity.fanart)
            has_valid_year = entity.year != 1900
            has_seller = bool(entity.studio)
            has_valid_title = bool(
                (entity.tagline and entity.tagline != entity.ui_code) or
                (entity.original.get('tagline') and entity.original['tagline'] != entity.ui_code) or
                (entity.title and entity.title != entity.ui_code)
            )
            has_valid_content = bool(entity.plot or entity.extras)

            if not (has_image or has_valid_year or has_seller or has_valid_title or has_valid_content):
                logger.warning(f"[{cls.site_name}] Info validation failed: Missing essential metadata for {code_part}. Marking as not found.")
                return None

            cls.finish_translation_work(entity)

            return entity

        return None


    @staticmethod
    def _extract_fc2com_title(h3_element):
        return ' '.join(h3_element.xpath(".//text()")).strip() if h3_element is not None else ""
