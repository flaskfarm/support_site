import base64
import unicodedata
from difflib import SequenceMatcher
from http.cookies import SimpleCookie
from types import SimpleNamespace
from urllib.parse import quote, quote_plus

from . import SiteUtil
from .site_util import (caching, encode_base64, merge_configured_headers,
                        parse_configured_headers)
from .entity_base import (EntityActor, EntityMovie2, EntityReview,
                          EntitySearchItemFtv, EntitySearchItemMovie,
                          EntityShow, EntityThumb)
from .setup import *


class SiteWatcha(object):
    site_name = 'watcha'
    site_base_url = 'https://thetvdb.com'

    _builtin_headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36',
        'X-Frograms-Client-Version': '2.1.0',
        'X-Frograms-Client': 'Galaxy-Web-App',
        'X-Frograms-App-Code': 'Galaxy',
        'X-Frograms-Galaxy-Language': 'ko',
        'X-Frograms-Galaxy-Region': 'KR',
        'X-Frograms-Version': '2.1.0',
        'X-Frograms-Device-Name': 'Chrome:142.0.0.0 Windows:NT 10.0'
    }
    default_headers = _builtin_headers.copy()

    IMAGE_QUALITIES = ['xlarge', 'large', 'medium', 'small']
    POSTER_QUALITIES = ['hd', *IMAGE_QUALITIES]
    STILLCUT_QUALITIES = ['original', 'fullhd', *IMAGE_QUALITIES]

    cache_enable = False
    cache_expiry = 60

    @classmethod
    def initialize(cls, watcha_cookie: str, use_proxy: bool = False, proxy_url: str = None, cache_enable: bool = False, cache_expiry: int = 60, headers: str = None, common_headers: str = None) -> None:
        cookies = SimpleCookie()
        try:
            cookies.load(watcha_cookie)
        except Exception:
            logger.exception('입력한 쿠키 값을 확인해 주세요.')
        cls._watcha_cookie = {key:morsel.value for key, morsel in cookies.items()}
        cls._use_proxy = use_proxy
        cls._proxy_url = proxy_url if cls._use_proxy else None
        configured = parse_configured_headers(headers or common_headers)
        cls.default_headers = (
            cls._builtin_headers.copy() if configured is None else merge_configured_headers({}, configured)
        )
        cls.cache_enable = cache_enable
        cls.cache_expiry = cache_expiry

    @classmethod
    def _search_api(cls, keyword, content_type='movies'):
        try:
            keyword = str(keyword if keyword is not None else '').strip()
            if not keyword:
                logger.warning("No keyword")
                return []
            url = 'https://pedia.watcha.com/api/searches?query=%s' % quote_plus(keyword, safe='')
            data = cls.get_json(url)
            if content_type == 'movies':
                return data['result']['movies']
            elif content_type == 'tv_seasons':
                return data['result']['tv_seasons']
        except Exception:
            logger.exception(f'keyword: {keyword}, content_type: {content_type}')

    @classmethod
    def info_basic(cls, code, entity, api_return=False):
        try:
            url = 'https://pedia.watcha.com/api/contents/%s' % code
            data = cls.get_json(url).get('result')
            if api_return:
                return data
            entity.title = data['title']
            entity.year = data['year']
            for item in data['credits']['result']:
                try:
                    actor = EntityActor('', site=cls.site_name)
                    actor.name_org = item['person']['name']
                    if item['person']['photo']:
                        actor.thumb = item['person']['photo']['medium']
                    credit_types = item.get('type', '').split('::')
                    credit_type = credit_types[-1]
                    if credit_type == 'Director' and type(entity) != EntityShow:
                        entity.director.append(item['person']['name'])
                    else:
                        entity.actor.append(actor)
                except Exception as e:
                    logger.error(f"Exception:{str(e)}")
                    logger.error(traceback.format_exc())
                    logger.debug(item)
            try: entity.runtime = int(data['duration']/60)
            except: pass
            try:
                entity.extra_info['title_en'] = data.get('eng_title', '')
                if not entity.extra_info['title_en']:
                    data['original_title'].encode('ascii')
                    entity.extra_info['title_en'] = data.get('original_title', '')
            except: pass
            entity.mpaa = data.get('film_rating_long') or data.get('age_rating_long') or data.get('age_rating_short', '')
            for item in data['genres']:
                entity.genre.append(item)
            try: entity.country.append(data['nations'][0]['name'])
            except: pass
            entity.originaltitle = data['original_title']
            images = {
                'posters': [data['poster'][q] for q in cls.POSTER_QUALITIES if q in (data.get('poster') or {})],
                'stillcuts': [data['stillcut'][q] for q in cls.STILLCUT_QUALITIES if q in (data.get('stillcut') or {})]
            }
            for key in images:
                if not images[key]: continue
                thumb_entity = EntityThumb(aspect='poster' if key == 'posters' else 'landscape', value=images[key][0], thumb=images[key][-1], site=cls.site_name, score=60)
                entity.thumb.append(thumb_entity) if type(entity) is EntityShow else entity.art.append(thumb_entity)
            entity.plot = data['description'] if data['description'] else ''
        except Exception as e:
            logger.error(f"Exception:{str(e)}")
            logger.error(traceback.format_exc())
            logger.error(f'code={code}')


    @classmethod
    def info_review(cls, code, entity, api_return=False):
        try:
            url = 'https://pedia.watcha.com/api/contents/%s/comments?filter=all&order=popular' % code
            data = cls.get_json(url)
            if api_return:
                return data
            cls._append_reviews(data, entity)
        except Exception as e:
            logger.error(f"Exception:{str(e)}")
            logger.error(traceback.format_exc())


    @classmethod
    def _append_reviews(cls, data, entity):
        try:
            for item in data['result']['result']:
                review = EntityReview(cls.site_name)
                review.text = u'[좋아요 : %s' % item['likes_count']
                review.source = ''
                review.author = item['user']['name']
                if item['user_content_action']['rating'] is not None:
                    review.text += ' / 평점 : %s' % (item['user_content_action']['rating']/2.0)
                    review.rating = item['user_content_action']['rating']
                review.link = ''
                tmp = item['text'].replace('\n', '\r\n')
                tmp = re.sub(r'[^ %s-=+,#/\?:^$.@*\"~&%%!\\|\(\)\[\]\<\>`\'A-Za-z0-9]' % u'ㄱ-ㅣ가-힣', ' ', tmp)
                review.text += ']   ' + tmp
                entity.review.append(review)
        except Exception as e:
            logger.error(f"Exception:{str(e)}")
            logger.error(traceback.format_exc())



    @classmethod
    def info_collection(cls, code, entity, api_return=False, like_count=100):
        try:
            url = 'https://pedia.watcha.com/api/contents/%s/decks' % code
            data = cls.get_json(url)
            if api_return:
                return data
            for item in data['result']['result']:
                if item['likes_count'] > like_count:
                    entity.tag.append(item['title'])
        except Exception as e:
            logger.error(f"Exception:{str(e)}")
            logger.error(traceback.format_exc())

    @classmethod
    def get_json(cls, url: str) -> dict | None:
        try:
            data = SiteUtil.get_response(
                url,
                headers=cls.default_headers,
                proxy_url=cls._proxy_url,
                cookies=cls._watcha_cookie,
            ).json()
            return data
        except:
            logger.error(traceback.format_exc())




class SiteWatchaMovie(SiteWatcha):
    module_char = 'M'
    site_char = 'X'

    @classmethod
    def info_api(cls, code):
        try:
            if code.startswith(cls.module_char + cls.site_char):
                code = code[2:]
            ret = {}
            ret['basic'] = cls.info_basic(code, None, api_return=True)
            ret['review'] = cls.info_review(code, None, api_return=True)
            ret['collection'] = cls.info_collection(code, None, api_return=True)
            return ret
        except Exception as e:
            logger.error(f"Exception:{str(e)}")
            logger.error(traceback.format_exc())

    @classmethod
    def search_api(cls, keyword):
        return cls._search_api(keyword, 'movies')

    @classmethod
    def search(cls, keyword, year=1900):
        logger.debug(f'Watcha Movie search: {keyword=} {year=}')
        cache_key = f"watcha:movie:search:{encode_base64(keyword)}:{str(year)}"
        if cached := caching(lambda: None, cache_key, cache_enable=cls.cache_enable, print_log=True)():
            return cached
        try:
            ret = {}
            data = cls.search_api(keyword)
            result_list = []
            if data is not None:
                for idx, item in enumerate(data):
                    entity = EntitySearchItemMovie(cls.site_name)
                    entity.code = cls.module_char + cls.site_char + item['code']
                    '''
                    https://pedia.watcha.com/ko-KR/contents/mWz3mPV
                    잭 화이트\x1d: 닐링 앳 더 앤썸 D.C.
                    '''
                    pritable_chars = [char for char in item['title'] if char.isprintable()]
                    entity.title = ''.join(pritable_chars)
                    if 'poster' in item and item['poster'] is not None and 'hd' in item['poster']:
                        entity.image_url = item['poster']['hd']
                    entity.year = item.get('year') or 1900
                    try: entity.desc = f"{item['nations'][0]['name']} - {item['director_names'][0]}"
                    except: pass
                    if SiteUtil.compare(keyword, entity.title):
                        if year != 1900:
                            if abs(entity.year-year) <= 1:
                                entity.score = 100
                            else:
                                entity.score = 80
                        else:
                            entity.score = 95
                    else:
                        entity.score = 80 - (idx*5)
                    result_list.append(entity.as_dict())
            if result_list:
                ret['ret'] = 'success'
                ret['data'] = result_list
                caching(lambda: ret, cache_key, cls.cache_expiry, cls.cache_enable)()
            else:
                ret['ret'] = 'empty'
        except Exception as e:
            logger.error(f"Exception:{str(e)}")
            logger.error(traceback.format_exc())
            ret['ret'] = 'exception'
            ret['data'] = str(e)
        return ret


    @classmethod
    def info(cls, code, like_count=100):
        logger.debug(f'Watcha Movie info: {code=} {like_count=}')
        cache_key = f"watcha:movie:info:{code[2:]}:{str(like_count)}"
        if cached := caching(lambda: None, cache_key, cache_enable=cls.cache_enable, print_log=True)():
            return cached
        try:
            ret = {}
            entity = EntityMovie2(cls.site_name, code)
            if code.startswith(cls.module_char + cls.site_char):
                code = code[2:]
            entity.code_list.append(['watcha_id', code])
            cls.info_basic(code, entity)
            cls.info_review(code, entity)
            cls.info_collection(code, entity, like_count=like_count)
            ret['ret'] = 'success'
            ret['data'] = entity.as_dict()
            caching(lambda: ret, cache_key, cls.cache_expiry, cls.cache_enable)()
        except Exception as e:
            logger.error(f"Exception:{str(e)}")
            logger.error(traceback.format_exc())
            ret['ret'] = 'exception'
            ret['data'] = str(e)
        return ret


class SiteWatchaTv(SiteWatcha):
    module_char = 'F'
    site_char = 'X'

    @classmethod
    def info_api(cls, code):
        try:
            if code.startswith(cls.module_char + cls.site_char):
                code = code[2:]
            ret = {}
            ret['basic'] = cls.info_basic(code, None, api_return=True)
            return ret
        except Exception as e:
            logger.error(f"Exception:{str(e)}")
            logger.error(traceback.format_exc())


    @classmethod
    def search_api(cls, keyword):
        return cls._search_api(keyword, 'tv_seasons')

    # 로마도 검색할 경우 리턴이 Rome이다.
    @classmethod
    def search(cls, keyword, year=None, season_count=None):
        logger.debug(f'Watcha TV search: {keyword=} {year=} {season_count=}')
        cache_key = f"watcha:tv:search:{encode_base64(keyword)}:{year}:{season_count}"
        if cached := caching(lambda: None, cache_key, cache_enable=cls.cache_enable, print_log=True)():
            return cached
        try:
            ret = {}
            data = cls.search_api(keyword)
            #logger.debug(json.dumps(data, indent=4))
            result_list = []
            for idx, item in enumerate(data):
                entity = EntitySearchItemFtv(cls.site_name)
                entity.code = cls.module_char + cls.site_char + item['code']
                entity.studio = item['channel_name']
                if entity.studio == None:
                    entity.studio = ''
                for tmp in item['nations']:
                    entity.country.append(tmp['name'])
                entity.title = item['title']
                entity.year = item['year']
                if 'poster' in item and item['poster'] is not None:
                    for tmp in ['hd', 'xlarge', 'large', 'medium', 'small']:
                        if tmp in item['poster']:
                            entity.image_url = item['poster'][tmp]
                            break
                regexes = [r'\s?%s\s?(?P<season_no>\d+)$' % u'시즌', r'\s(?P<season_no>\d{1,2})\s[$\:]']
                series_insert = False
                for regex in regexes:
                    match = re.search(regex, entity.title)
                    if match:
                        series_name = entity.title.split(match.group(0))[0].strip()
                        entity.extra_info['series_name'] = series_name
                        if series_name != entity.title:
                            series = None
                            for item in result_list:
                                if item['title'] == series_name:
                                    series = item
                                    break
                            if series is None:
                                series = EntitySearchItemFtv(cls.site_name)
                                series.title = series_name
                                series = series.as_dict()
                                result_list.append(series)
                            season_number = match.group('season_no')
                            try:
                                season_number = int(season_number)
                            except Exception:
                                logger.warning(f"Unknown season number: {season_number}")
                            series['seasons'].append({'season_no':season_number, 'year':entity.year, 'info':entity.as_dict()})
                            series['seasons'] = sorted(series['seasons'], key=lambda k: k['season_no'], reverse=False)
                            series_insert = True
                            break
                if series_insert:
                    continue
                result_list.append(entity.as_dict())

            for idx, item in enumerate(result_list):
                if len(item['seasons']) > 0:
                    """
                    2025-09-11 halfaider
                    여러 시즌이 존재하는 TV 쇼는 대표 TV 쇼 객체를 만들어서 각 시즌을 첨부함.
                    그런데 대표 TV 쇼는 임의로 생성했기 때문에 code가 없음.
                    Plex에서 검색 결과물로 대표 TV 쇼를 선택하면 code가 없어서 에이전트를 찾지 못하는 오류가 발생함.
                    대표 TV 쇼의 데이터를 첫번째 시즌 데이터로 대체.
                    """
                    first_season = item['seasons'][0]
                    item['year'] = first_season['year']
                    item["code"] = item.get("code") or first_season["info"]["code"]
                    item["studio"] = item.get("studio") or first_season["info"]["studio"]
                    item["image_url"] = item.get("image_url") or first_season["info"]["image_url"]
                    item["country"] = item.get("country") or first_season["info"]["country"]
                if (SiteUtil.is_hangul(item['title']) and SiteUtil.is_hangul(keyword)) or (not SiteUtil.is_hangul(item['title']) and not SiteUtil.is_hangul(keyword)):
                    if SiteUtil.compare(item['title'], keyword):
                        if year is not None:
                            if abs(item['year']-year) < 1:
                                item['score'] = 100
                            else:
                                item['score'] = 80
                        else:
                            item['score'] = 95
                    else:
                        item['score'] = 80 - (idx*5)

                else:
                    if year is not None:
                        if abs(item['year']-year) < 1:
                            item['score'] = 100
                        else:
                            item['score'] = 80
                    else:
                        item['score'] = 80 - (idx*5)
                logger.debug('[%s] [%s] [%s] [%s] [%s]', item['title'], item['title_original'], item['year'], year, item['score'])
            result_list = sorted(result_list, key=lambda k: k['score'], reverse=True)

            for item in result_list:
                if len(item['seasons']) > 0:
                    season_data = cls.info_basic(item['seasons'][0]['info']['code'][2:], None, api_return=True)
                else:
                    season_data = cls.info_basic(item['code'][2:], None, api_return=True)
                #logger.debug(season_data['eng_title'])
                try: item['title_en'] = season_data['eng_title']
                except: item['title_en'] = None
                logger.debug('%s %s %s' % (item['title'], 'eng_title' in season_data, item['title_en']))

            if season_count is not None:
                for item in result_list:
                    if len(result_list[0]['seasons']) != season_count:
                        item['score'] += -5
            result_list = sorted(result_list, key=lambda k: k['score'], reverse=True)
            if result_list:
                ret['ret'] = 'success'
                ret['data'] = result_list
                caching(lambda: ret, cache_key, cls.cache_expiry, cls.cache_enable)()
            else:
                ret['ret'] = 'empty'
        except Exception as e:
            logger.error(f"Exception:{str(e)}")
            logger.error(traceback.format_exc())
            ret['ret'] = 'exception'
            ret['data'] = str(e)
        return ret


    @classmethod
    def info(cls, code):
        logger.debug(f'Watcha TV info: {code=}')
        cache_key = f"watcha:tv:info:{code[2:]}"
        if cached := caching(lambda: None, cache_key, cache_enable=cls.cache_enable, print_log=True)():
            return cached
        try:
            ret = {}
            entity = EntityShow(cls.site_name, code)
            if code.startswith(cls.module_char + cls.site_char):
                code = code[2:]
            cls.info_basic(code, entity)
            ret['ret'] = 'success'
            ret['data'] = entity.as_dict()
            caching(lambda: ret, cache_key, cls.cache_expiry, cls.cache_enable)()
        except Exception as e:
            logger.error(f"Exception:{str(e)}")
            logger.error(traceback.format_exc())
            ret['ret'] = 'exception'
            ret['data'] = str(e)
        return ret





    # 시즌 리뷰 ------------------------------------------------------------
    # 왓챠는 시리즈 없이 시즌이 각각의 작품이다. '기묘한 이야기 시즌 2', '어떤 마술의 금서목록 3기'
    SEASON_SUFFIX = re.compile(r'\s*(?:시즌\s*(?P<season>\d+)|(?P<gi>\d+)\s*기)\s*$')

    @classmethod
    def split_season_title(cls, title):
        title = (title or '').strip()
        match = cls.SEASON_SUFFIX.search(title)
        season_no = int(match.group('season') or match.group('gi')) if match else None
        return cls.SEASON_SUFFIX.sub('', title).split(u'시즌')[0].strip(), season_no

    @classmethod
    def series_seasons(cls, code):
        """현재 시즌을 포함한 같은 시리즈의 전체 시즌. 상세 응답의 series 필드는 일부만 담긴다.
        단일 작품은 빈 목록, 요청 실패는 None."""
        seasons = []
        url = 'https://pedia.watcha.com/api/contents/%s/series' % code
        for _ in range(5):
            data = cls.get_json(url)
            result = data.get('result') if isinstance(data, dict) else None
            if not isinstance(result, dict):
                return None
            seasons += result.get('result') or []
            if not result.get('next_uri'):
                break
            url = 'https://pedia.watcha.com' + result['next_uri']
        return seasons

    @classmethod
    def search_season_codes(cls, title, year=None, original_title=None):
        """TMDB 시리즈 제목과 첫 방영 연도로 왓챠 시즌 코드를 찾는다. 반환 {시즌 번호: 코드}.
        왓챠에 없으면 {}, 요청 실패는 None."""
        base = cls.split_season_title(title)[0]
        items = cls.search_api(base)
        if items is None:
            return None
        # 영화와 같은 기준: 제목 일치 + 연도 ±1 = 100, 제목만 일치 = 80, 85 초과만 채택
        best, best_score, title_hits = None, 0, []
        for idx, item in enumerate(items):
            if SiteUtil.compare(cls.split_season_title(item['title'])[0], base):
                title_hits.append(item)
                score = 95 if not year else (100 if abs((item.get('year') or 0) - year) <= 1 else 80)
            else:
                score = 80 - idx * 5
            if score > best_score:
                best, best_score = item, score
        matched, seasons = None, None
        if best is not None and best_score > 85:
            matched = best
            seasons = cls.series_seasons(matched['code'])
            if seasons is None:
                return None
        elif title_hits and year:
            # 검색 결과에 앞 시즌이 빠진 경우: 전체 시즌의 첫 연도로 다시 확인
            tmp = cls.series_seasons(title_hits[0]['code'])
            if tmp is None:
                return None
            first_year = min([x['year'] for x in tmp + [title_hits[0]] if x.get('year')] or [0])
            if abs(first_year - year) <= 1:
                matched, seasons = title_hits[0], tmp
        if matched is None and original_title and not SiteUtil.compare(original_title, base):
            # TMDB 한글 제목이 왓챠와 다른 경우: 원제로 검색하고 상세의 원제로 확인
            for item in (cls.search_api(original_title) or [])[:3]:
                info = cls.info_basic(item['code'], None, api_return=True)
                if not info or not cls.same_title(info.get('original_title'), original_title):
                    continue
                tmp = cls.series_seasons(item['code'])
                if tmp is None:
                    return None
                first_year = min([x['year'] for x in tmp + [info] if x.get('year')] or [0])
                if not year or abs(first_year - year) <= 1:
                    matched, seasons = item, tmp
                    break
        if matched is None:
            return {}
        ret, unnumbered = {}, []
        for item in seasons or [matched]:
            season_no = cls.split_season_title(item['title'])[1]
            if season_no is None:
                unnumbered.append(item['code'])
            else:
                ret.setdefault(season_no, item['code'])
        # 시즌 표기가 없는 단일 작품은 1시즌으로만 본다
        if unnumbered and 1 not in ret:
            ret[1] = unnumbered[0]
        return ret

    @classmethod
    def same_title(cls, a, b):
        a = SiteUtil.remove_special_char(a or '').replace(' ', '').lower()
        b = SiteUtil.remove_special_char(b or '').replace(' ', '').lower()
        return bool(a and b) and (a == b or a in b or b in a)

    @classmethod
    def info_season_review(cls, title, year=None, original_title=None, season_no=1):
        """시즌 리뷰. 영화와 같은 인기순 코멘트이며 형식도 같다.
        매칭되지 않거나 리뷰가 없으면 [], 요청 실패는 None."""
        logger.debug(f'Watcha TV season review: {title=} {year=} {original_title=} {season_no=}')
        try: year = int(year) if year else None
        except (TypeError, ValueError): year = None
        cache_key = f"watcha:tv:season_review:{encode_base64(title)}:{year}:{season_no}"
        if cached := caching(lambda: None, cache_key, cache_enable=cls.cache_enable, print_log=True)():
            return cached
        try:
            codes = cls.search_season_codes(title, year=year, original_title=original_title)
            if codes is None:
                return None
            code = codes.get(season_no)
            if not code:
                return []
            ret = cls.content_reviews(code)
            if ret is None:
                return None
            caching(lambda: ret, cache_key, cls.cache_expiry, cls.cache_enable)()
            return ret
        except Exception as e:
            logger.error(f"Exception:{str(e)}")
            logger.error(traceback.format_exc())

    @classmethod
    def content_reviews(cls, code):
        """왓챠 작품(시즌) 하나의 인기순 코멘트. 영화와 형식이 같다. 요청 실패는 None."""
        data = cls.info_review(code, None, api_return=True)
        if not isinstance(data, dict) or not isinstance(data.get('result'), dict):
            return None
        holder = SimpleNamespace(review=[])
        cls._append_reviews(data, holder)
        ret = []
        for review in holder.review:
            review = review.as_dict()
            review['source'] = 'Watcha'
            review['link'] = 'https://pedia.watcha.com/ko-KR/contents/%s' % code
            ret.append(review)
        return ret




class SiteWatchaKTv(SiteWatchaTv):
    module_char = 'K'

    # 시즌 리뷰(KTV) --------------------------------------------------------
    # KTV 작품은 Daum 프로그램 하나 = 한 시즌이고, 왓챠도 시즌마다 작품이 따로 있다.
    # 제목(시즌 번호 포함)·연도·채널을 비교하고, 양쪽에 있는 OTT 링크 ID로 확인한다.
    # 넷플릭스처럼 OTT ID가 시리즈 단위인 경우가 있어 시즌은 제목의 시즌 번호와 연도로 가린다.
    OTT_LINKS = (
        ('netflix_id', 'netflix', re.compile(r'netflix\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?title/(\d+)')),
        ('tving_id', 'tving', re.compile(r'tving\.com/(?:contents|vod/player)/(P[0-9]{6,12})')),
        ('wavve_id', 'wavve', re.compile(r'wavve\.com/[^?]*\?(?:.*&)?programid=([0-9A-Za-z_.-]{3,60})')),
        ('coupang_id', 'coupang_play', re.compile(r'coupangplay\.com/(?:titles|content)/([0-9a-f-]{36})')),
    )
    # '환승연애 3', '환승연애3', '기묘한 이야기 시즌 2', '어떤 마술의 금서목록 3기'. '1988'처럼 붙은 숫자는 시즌이 아니다.
    KTV_SEASON = re.compile(r'^(?P<base>.*?)\s*(?:(?:시즌|season)\s*(?P<a>\d{1,2})|(?P<b>\d{1,2})\s*기|(?<![\d.])(?P<c>\d{1,2}))\s*$', re.I)
    # 채널 비교는 양쪽 모두 아는 방송사·OTT일 때만 한다. 제작사·유튜브 등은 모른다고 본다.
    CHANNELS = {
        '넷플릭스': 'netflix', '티빙': 'tving', '웨이브': 'wavve', '쿠팡플레이': 'coupangplay', '왓챠': 'watcha',
        '디즈니': 'disney', '디즈니플러스': 'disney', 'disneyplus': 'disney', '애플tv': 'appletv', 'appletvplus': 'appletv',
        'kbs1tv': 'kbs1', 'kbs2tv': 'kbs2', '라이프타임': 'lifetime', '채널a': 'channela', 'tv조선': 'tvchosun',
        '투니버스': 'tooniverse', '애니맥스': 'animax', '엠넷': 'mnet',
    }
    KNOWN_CHANNELS = ('netflix', 'tving', 'wavve', 'coupangplay', 'watcha', 'disney', 'appletv', 'lifetime',
                      'channela', 'tvchosun', 'tooniverse', 'animax', 'mnet', 'jtbc', 'tvn', 'ena', 'mbn', 'ocn')
    BROADCASTERS = ('kbs', 'mbc', 'sbs', 'ebs')
    ACCEPT = 85

    @classmethod
    def info_ktv_review(cls, show):
        """KTV 작품(= 한 시즌)의 왓챠 리뷰. 형식은 영화·FTV 시즌 리뷰와 같다.
        매칭되지 않거나 리뷰가 없으면 [], 요청 실패는 None."""
        code = str(show.get('code') or '')
        cache_key = f"watcha:ktv:review:{code}"
        if cached := caching(lambda: None, cache_key, cache_enable=cls.cache_enable, print_log=True)():
            return cached
        try:
            content = cls.find_ktv_content(show)
            if content is None:
                return None
            if not content:
                logger.debug(f"Watcha KTV review: no match {code=} title={show.get('title')}")
                return []
            ret = cls.content_reviews(content)
            if ret is None:
                return None
            logger.debug(f"Watcha KTV review: {code=} -> {content} ({len(ret)})")
            caching(lambda: ret, cache_key, cls.cache_expiry, cls.cache_enable)()
            return ret
        except Exception as e:
            logger.error(f"Exception:{str(e)}")
            logger.error(traceback.format_exc())

    @classmethod
    def find_ktv_content(cls, show):
        """KTV 작품에 해당하는 왓챠 작품 코드. 없으면 '', 요청 실패는 None."""
        code = str(show.get('code') or '')
        if code[:2] == 'KX' and len(code) > 2:
            return code[2:]  # 왓챠에서 가져온 KTV 작품
        ctx = cls.ktv_context(show)
        if not ctx['names']:
            return ''
        details = {}

        def ott_of(content_code):
            """상세의 OTT 링크로 확인한 결과(True·False·None). 요청 실패는 'fail'."""
            if content_code not in details:
                details[content_code] = cls.info_basic(content_code, None, api_return=True)
            detail = details[content_code]
            if not isinstance(detail, dict):
                return 'fail'
            return cls.ott_match(ctx['ids'], cls.content_ott_ids(detail))

        # Daum이 왓챠 링크를 가진 작품은 그 작품이 같은 시즌인지만 확인한다.
        if ctx['ids'].get('watcha_id'):
            if ott_of(ctx['ids']['watcha_id']) == 'fail':
                return None
            detail = details[ctx['ids']['watcha_id']]
            if detail.get('content_type') == 'tv_seasons' and cls.judge(ctx, detail, ott=True) >= cls.ACCEPT:
                return detail['code']
        scored, seen, failed = [], set(), False
        for query in ctx['queries']:
            items = cls.search_api(query)
            if items is None:
                failed = True
                continue
            for item in items:
                if isinstance(item, dict) and item.get('code') and item['code'] not in seen:
                    seen.add(item['code'])
                    scored.append((cls.judge(ctx, item), len(scored), item))
            if any(score >= cls.ACCEPT for score, _, _ in scored):
                break
        if not scored:
            return None if failed else ''
        scored.sort(key=lambda x: (-x[0], x[1]))
        # 1) 제목·연도·채널로 확실한 후보. OTT ID가 있으면 어긋나지 않는지 확인한다.
        # 2) 애매한 후보(비슷한 제목, 연도·채널 일부 불일치)는 OTT ID가 같을 때만 채택한다.
        # 같은 점수의 다른 작품이 남으면(예: 연도를 모르는 동명 작품) 고르지 않는다.
        sure = [(score, item) for score, _, item in scored if score >= cls.ACCEPT][:3]
        unsure = [(score, item) for score, _, item in scored if 0 < score < cls.ACCEPT][:2] if ctx['ids'] else []
        for pool in (sure, unsure):
            best = []
            for index, (score, item) in enumerate(pool):
                if best and best[0][0] >= cls.ACCEPT and score < pool[0][0]:
                    break  # 검색 점수가 더 낮은 후보는 볼 필요가 없다
                ott = ott_of(item['code']) if ctx['ids'] else None
                if ott == 'fail':
                    return None
                best.append((cls.judge(ctx, item, ott=ott), index, item))
            best.sort(key=lambda x: (-x[0], x[1]))
            if best and best[0][0] >= cls.ACCEPT:
                if len(best) > 1 and best[1][0] == best[0][0]:
                    logger.debug(f"Watcha KTV review: ambiguous {[x[2]['code'] for x in best]}")
                    return ''
                return best[0][2]['code']
        # 3) 같은 시리즈의 다른 시즌만 검색된 경우: 그 시리즈의 시즌 목록에서 찾는다.
        base = cls.season_key(cls.main_title(ctx['names'][0]))[0]
        for _, _, item in scored:
            if base and cls.season_key(cls.main_title(item.get('title')))[0] == base:
                seasons = cls.series_seasons(item['code'])
                if seasons is None:
                    return None
                for season in seasons:
                    if season.get('code') and season['code'] not in seen and cls.judge(ctx, season) >= cls.ACCEPT:
                        ott = ott_of(season['code']) if ctx['ids'] else None
                        if ott == 'fail':
                            return None
                        if cls.judge(ctx, season, ott=ott) >= cls.ACCEPT:
                            return season['code']
                break
        return ''

    @classmethod
    def ktv_context(cls, show):
        title = str(show.get('title') or '').strip()
        names = [n for n in dict.fromkeys([title, str(show.get('originaltitle') or '').strip()]) if n]
        # 왓챠 검색은 '몰랑 2', '세계 제일의 첫사랑 2기'처럼 시즌이 붙으면 비는 경우가 있어 시즌을 뗀 제목으로도 찾는다.
        match = cls.KTV_SEASON.match(title)
        base = match.group('base').strip() if match and cls.plain(match.group('base')) else ''
        queries = [q for q in dict.fromkeys([title, base, cls.main_title(title)]) if q]
        year = None
        for value in (show.get('year'), str(show.get('premiered') or '')[:4]):
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
            if 1900 < value < 2100:
                year = value
                break
        info = show.get('extra_info') or {}
        ids = {key: str(info.get(key) or '').strip() for key, _, _ in cls.OTT_LINKS}
        ids['watcha_id'] = str(info.get('watcha_id') or '').strip()
        code = str(show.get('code') or '')
        if code[:2] == 'KV' and not ids['tving_id']:
            ids['tving_id'] = code[2:]
        if code[:2] == 'KW' and not ids['wavve_id']:
            ids['wavve_id'] = code[2:]
        if not ids['tving_id'].startswith('P'):
            ids['tving_id'] = ''  # Daum의 회차 ID(E…)는 작품 ID와 비교할 수 없다
        return {'names': names, 'queries': queries, 'year': year, 'studio': show.get('studio') or '',
                'ids': {k: v for k, v in ids.items() if v}}

    @classmethod
    def judge(cls, ctx, item, ott=None):
        """후보 점수. ACCEPT 이상이면 같은 시즌 작품으로 본다.
        ott: 상세의 OTT 링크가 같으면 True, 같은 서비스인데 다르면 False, 비교할 수 없으면 None."""
        title = item.get('title')
        mine_base, mine_no = cls.season_key(cls.main_title(ctx['names'][0]))
        their_base, their_no = cls.season_key(cls.main_title(title))
        if mine_base and mine_base == their_base and (mine_no or 1) != (their_no or 1):
            return 0  # 같은 시리즈의 다른 시즌
        level = cls.title_level(ctx['names'], title)
        year = item.get('year')
        dy = abs(year - ctx['year']) if isinstance(year, int) and year and ctx['year'] else None
        channel = cls.same_channel(ctx['studio'], item.get('channel_name'))
        if ott is True:
            if level >= 2 or (level and dy is not None and dy <= 1):
                return 100
            return 90 if dy == 0 else 0
        if ott is False:
            return 85 if level == 3 and dy == 0 else 0
        if level == 3:
            if dy is None:
                return 90 if channel is not False else 75
            if dy <= 1:
                return (100 if dy == 0 else 95) if channel is not False else (85 if dy == 0 else 80)
            return 50  # 연도가 다르면 동명 작품·리메이크일 수 있어 OTT ID가 같을 때만 채택
        if level == 2:
            if dy is not None and dy <= 1:
                return 90 if channel is not False else (85 if dy == 0 else 70)
            if dy is None:
                return 85 if channel else 70
            return 50
        if level == 1:
            if dy is not None and dy <= 1:
                return 85 if channel else 70
            return 0
        if level:
            return 60 if dy is not None and dy <= 1 else 0
        return 0

    @classmethod
    def plain(cls, text):
        return ''.join(ch for ch in unicodedata.normalize('NFKC', str(text or '')).lower() if ch.isalnum())

    @classmethod
    def main_title(cls, title):
        """부제·괄호를 뗀 본제목. '신병4 : 사보타주' → '신병4', '핑크퐁 공룡 유치원 (영어)' → '핑크퐁 공룡 유치원'."""
        title = re.sub(r'[\(\[][^\)\]]*[\)\]]', ' ', str(title or '')).strip()
        return re.split(r'\s*[:：]\s*|\s+[-–|]\s+', title, maxsplit=1)[0].strip()

    @classmethod
    def season_key(cls, title):
        """(시즌 표기를 뗀 제목, 시즌 번호). 표기가 없으면 번호는 None."""
        title = str(title or '').strip()
        match = cls.KTV_SEASON.match(title)
        if match and cls.plain(match.group('base')):
            return cls.plain(match.group('base')), int(match.group('a') or match.group('b') or match.group('c'))
        return cls.plain(title), None

    @classmethod
    def title_level(cls, names, title):
        """3 같은 제목, 2 시즌 표기 방식만 다름, 1 부제·괄호를 뺀 본제목이 같음, 0.5 비슷함, 0 다름."""
        level, plain = 0, cls.plain(title)
        brackets = lambda text: sorted(cls.plain(x) for x in re.findall(r'[\(\[]([^\)\]]*)[\)\]]', str(text or '')))
        for name in names:
            if plain and cls.plain(name) == plain:
                return 3
            # '(영어)'처럼 괄호 안이 다르면 다른 판이다
            pairs = [(name, title, 2)] + ([(cls.main_title(name), cls.main_title(title), 1)] if brackets(name) == brackets(title) else [])
            for a, b, value in pairs:
                (base_a, no_a), (base_b, no_b) = cls.season_key(a), cls.season_key(b)
                if base_a and base_a == base_b and (no_a or 1) == (no_b or 1):
                    level = max(level, value)
                    break
            mine = cls.plain(name)
            if not level and min(len(mine), len(plain)) >= 3 and SequenceMatcher(None, mine, plain).ratio() >= 0.8:
                level = 0.5
        return level

    @classmethod
    def channel(cls, name):
        """알려진 방송사·OTT의 이름. 모르는 채널(제작사·유튜브 등)은 ''."""
        key = cls.plain(name)
        key = cls.CHANNELS.get(key, key)
        if key in cls.KNOWN_CHANNELS or key[:3] in cls.BROADCASTERS:
            return key
        return ''

    @classmethod
    def same_channel(cls, a, b):
        """같은 채널이면 True, 다르면 False, 한쪽을 모르면 None. KBS1·KBS2·KBS 드라마처럼 같은 방송사도 같다고 본다."""
        a, b = cls.channel(a), cls.channel(b)
        if not a or not b:
            return None
        return a == b or (a[:3] == b[:3] and a[:3] in cls.BROADCASTERS)

    @classmethod
    def content_ott_ids(cls, detail):
        """왓챠 상세의 외부 서비스 링크에서 OTT ID를 꺼낸다. 왓챠 작품 코드는 왓챠 링크 ID와 같다."""
        services = {str(s.get('id')): s for s in detail.get('external_services') or [] if isinstance(s, dict)}
        ids = {}
        for key, service, pattern in cls.OTT_LINKS:
            match = pattern.search(cls.outlink((services.get(service) or {}).get('href')))
            if match:
                ids[key] = match.group(1)
        if detail.get('code'):
            ids['watcha_id'] = detail['code']
        return ids

    @staticmethod
    def outlink(href):
        # 왓챠 외부 링크는 redirect.watcha.com/galaxy/<urlsafe base64 주소>로 감싸져 있다.
        href = str(href or '')
        if 'redirect.watcha.com' not in href:
            return href
        token = href.rstrip('/').rsplit('/', 1)[-1]
        try:
            return base64.urlsafe_b64decode(token + '=' * (-len(token) % 4)).decode('utf-8', 'replace')
        except ValueError:
            return ''

    @staticmethod
    def ott_match(mine, theirs):
        """같은 서비스 ID가 하나라도 같으면 True, 겹치는 서비스 ID가 모두 다르면 False, 겹치는 게 없으면 None."""
        common = [key for key in mine if key in theirs]
        if not common:
            return None
        return any(mine[key] == theirs[key] for key in common)
