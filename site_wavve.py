from . import SupportWavve
from .site_util import SiteUtil
from .site_util import caching, encode_base64
from .entity_base import (EntityActor, EntityMovie2, EntityRatings,
                          EntitySearchItemMovie, EntitySearchItemTv,
                          EntityShow, EntityThumb)
from .setup import *

channelname_map = {
    u'카카오M' : 'kakaoTV',
    u'KBS 2TV' : 'KBS2',
    u'KBS 1TV' : 'KBS1',
}
mpaa_map = {'0' : u'모든 연령 시청가', '7' : u'7세 이상 시청가', '12' : u'12세 이상 시청가', '15' : u'15세 이상 시청가', '19' : u'19세 이상 시청가'}

movie_mpaa_map = {'0' : u'전체 관람가', '12': u'12세 관람가', '15': u'15세 관람가', '18' : u'청소년 관람불가', '21' : u'청소년 관람불가'}

class SiteWavve(object):
    site_name = 'wavve'

    cache_enable = False
    cache_expiry = 60
    episode_max_pages = 9

    @classmethod
    def initialize(
        cls, cache_enable: bool = False, cache_expiry: int = 60, episode_max_pages: int | None = None,
    ) -> None:
        cls.cache_enable = cache_enable
        cls.cache_expiry = cache_expiry
        cls.episode_max_pages = 9 if episode_max_pages is None else max(1, episode_max_pages)

    @classmethod
    def change_daum_channelname(cls, channelname):
        if channelname in channelname_map:
            return channelname_map[channelname]
        return channelname

    @classmethod
    def trim_program_id(cls, code):
        code, delimiter, trailing = code.partition('&')
        return code


# 2024-06-08
#https://image.wavve.com/v1/thumbnails/480_720_20_80/BMS/program_poster/201904/C3701_C37000000068_2.jpg
#https://img.pooq.co.kr/BMS/program_poster/201904/C3701_C37000000068_2.jpg



class SiteWavveTv(SiteWavve):
    module_char = 'K'
    site_char = 'W'


    @classmethod
    def search(cls, keyword, **kwargs):
        logger.debug(f'Wavve TV search: {keyword=}')
        cache_key = f"wavve:tv:search:{encode_base64(keyword)}"
        if cached := caching(lambda: None, cache_key, cache_enable=cls.cache_enable, print_log=True)():
            return cached
        try:
            ret = {}
            search_list = SupportWavve.search_tv(keyword)
            if search_list:
                show_list = []
                count_100 = 0
                for idx, item in enumerate(search_list):
                    entity = EntitySearchItemTv(cls.site_name)
                    entity.title = item['title_list'][0]['text']
                    if entity.title.find('[스페셜]') != -1:
                        continue
                    entity.code = None
                    for event in item.get('event_list') or ():
                        if event.get('type') != 'on-navigation':
                            continue
                        match = re.search(r'id=(?P<code>[^&\n]+)', event.get('url') or '')
                        if match:
                            entity.code = (kwargs['module_char'] if 'module_char' in kwargs else cls.module_char) + cls.site_char + match.group('code')
                            break
                    if not entity.code:
                        logger.error(f"프로그램 ID를 찾지 못 했습니다: {entity.title}")
                        continue
                    item['thumbnail'] = item['thumbnail'].replace('img.pooq.co.kr/BMS/program_poster', 'image.wavve.com/v1/thumbnails/480_720_20_80/BMS/program_poster')
                    entity.image_url = SiteUtil.normalize_url(item['thumbnail'])
                    if SiteUtil.compare_show_title(entity.title, keyword):
                        entity.score = 100 - count_100
                        count_100 += 1
                    else:
                        entity.score = 60 - idx * 5
                    show_list.append(entity.as_dict())
                ret['ret'] = 'success'
                ret['data'] = show_list
            else:
                ret['ret'] = 'empty'
        except Exception as e:
            logger.exception(f"검색에 실패했습니다: {keyword=}")
            ret['ret'] = 'exception'
            ret['data'] = str(e)
        caching(lambda: ret, cache_key, cls.cache_expiry, cls.cache_enable)()
        return ret


    @classmethod
    def apply_tv_by_search(cls, show, force_search_title=None):
        try:
            """
            2025.11.12 halfaider

            Daum 검색 결과에 wavve_id가 있으면 바로 적용
            wavve는 tving과 달리 메타데이터 플러그인의 info()에서 wavve_id가 있는지 검사하지 않음

            """
            if wavve_id := (show.get('extra_info') or {}).get('wavve_id'):
                info = caching(SupportWavve.vod_programs_programid, f"wavve:tv:programs:{wavve_id}", cls.cache_expiry, cls.cache_enable)(wavve_id)
                if info:
                    cls._apply_tv_by_program(show, info)
                    return
            keyword = force_search_title if force_search_title is not None else show['title']
            data = cls.search(keyword)
            if data['ret'] == 'success':
                data = data['data']
                for item in data:
                    refined_keyword = SiteUtil.get_show_compare_text(keyword).lower()
                    refined_title = SiteUtil.get_show_compare_text(item['title']).lower()
                    if not (
                        SiteUtil.compare(refined_title, refined_keyword) or
                        SiteUtil.compare(cls.change_daum_channelname(item['title']), keyword)
                    ):
                        logger.debug(f'Not match: {show["title"]=} {item["title"]=}')
                        continue
                    info = caching(SupportWavve.vod_programs_programid, f"wavve:tv:programs:{item['code'][2:]}", cls.cache_expiry, cls.cache_enable)(item['code'][2:])
                    if not info:
                        continue
                    # 2021-10-03  JTBC2 부자의 탄생
                    # Daum 검색 -> 회차정보 없음 -> 동명 드라마 에피 정보가 들어가버림
                    # 스튜디오로나 첫날짜가 같다면 동일로 판단. 이것들 정보가 항상 있는지 파악 못함
                    """
                    2025.11.11 halfaider
                    기존에는 TV 쇼의 타이틀 뿐만 아니라 첫방영일 혹은 스튜디오 정보도 같아야 동일한 TV쇼로 취급
                    하지만 스튜디오와 첫방영일 정보까지 비교하기에는 파싱된 데이터가 부실함
                    스튜디오 별칭 목록을 만들어서 예외를 허용하는 방식을 시도했으나 별칭 목록을 관리하는 것이 번거로움
                    그래서 기본 매칭과 엄격한 매칭을 나눠서 판단하기로 결정

                    - 기본 매칭: 타이틀 일치
                    - 엄격한 매칭: 타이틀 일치, 첫방영일 혹은 스튜디오가 일치

                    엄격한 조건으로 검증해야 하는 TV 쇼의 타이틀을 목록화(블랙리스트)
                    """
                    if (
                        show.get('code') not in SiteUtil.loose_match_shows
                        and show['premiered'] != info['firstreleasedate']
                        and not SiteUtil.is_same_channel(show['studio'], info['cpname'])
                    ):
                        logger.debug(f'Not match: {show["title"]=} {item["title"]=} {show["studio"]=} {info["cpname"]=} {show["premiered"]=} {info["firstreleasedate"]=}')
                        continue
                    cls._apply_tv_by_program(show, info)
                    break
        except Exception:
            logger.exception('TV 쇼 매칭 중 오류가 발생했습니다.')


    @classmethod
    def _apply_tv_by_program(cls, show, program_info, all_episode=True):
        try:
            show['extra_info']['wavve_id'] = program_info['programid']
            if program_info.get('programsynopsis'):
                show['plot'] = program_info['programsynopsis'].replace('<br>', '\r\n')
            score = 70
            show['thumb'].append(EntityThumb(aspect='landscape', value=SiteUtil.normalize_url(program_info['image']), site=cls.site_name, score=0).as_dict())
            program_info['posterimage']= program_info['posterimage'].replace('img.pooq.co.kr/BMS/program_poster', 'image.wavve.com/v1/thumbnails/480_720_20_80/BMS/program_poster')
            show['thumb'].append(EntityThumb(aspect='poster', value=SiteUtil.normalize_url(program_info['posterimage']), site=cls.site_name, score=score).as_dict())
            logo_image = program_info.get('programtitlelogoimage') or program_info.get('seasontitlelogoimage') or ''
            if logo_image:
                show['thumb'].append(EntityThumb(aspect='logo', value=SiteUtil.normalize_url(logo_image), site=cls.site_name, score=100).as_dict())

            epi = None
            max_pages = cls.episode_max_pages if all_episode else 1
            for page in range(1, max_pages + 1):
                cache_key = f"wavve:tv:programs:{program_info['programid']}:episodes:page:{page}"
                episode_data = caching(SupportWavve.vod_program_contents_programid, cache_key, cls.cache_expiry, cls.cache_enable)(program_info['programid'], page=page)
                logger.debug("에피소드 조회: program_id=%s page=%s max_pages=%s", program_info['programid'], page, cls.episode_max_pages)
                for epi in episode_data['list']:
                    try:
                        tmp = epi['episodenumber'].split('-')
                        if len(tmp) == 1:
                            epi_no = int(tmp[0])
                        else:
                            epi_no = int(tmp[1]) / 2
                    except: continue
                    epi_num = epi_no
                    if epi_num not in show['extra_info']['episodes']:
                        show['extra_info']['episodes'][epi_num] = {}

                    show['extra_info']['episodes'][epi_num][cls.site_name] = {
                        'code' : cls.module_char + cls.site_char + epi['contentid'],
                        'thumb' : SiteUtil.normalize_url(epi['image']),
                        'plot' : epi['synopsis'].replace('<br>', '\r\n'),
                        'premiered' : epi['releasedate'],
                        'title' : epi['episodetitle'],
                    }
                if episode_data['pagecount'] == episode_data['count']:
                    break
            # 방송정보에 없는 데이터 에피소드에서 빼서 입력
            if epi:
                if not show.get('mpaa'):
                    show['mpaa'] = mpaa_map.get(epi.get('targetage')) or mpaa_map['0']

                if len(show['actor']) == 0:
                    for item in epi['episodeactors'].split(','):
                        tmp = item.strip()
                        if tmp:
                            actor = EntityActor(tmp)
                            actor.name_org = item.strip()
                            show['actor'].append(actor.as_dict())

        except Exception as e:
            logger.error(f"Exception:{str(e)}")
            logger.error(traceback.format_exc())


    @classmethod
    def info(cls, code, all_episode=True):
        logger.debug(f'Wavve TV info: {code=} {all_episode=}')
        cache_key = f"wavve:tv:info:{code[2:]}"
        if all_episode:
            cache_key += f":episodes:pages:{cls.episode_max_pages}"
        else:
            cache_key += f":episodes:page:1"
        if cached := caching(lambda: None, cache_key, cache_enable=cls.cache_enable, print_log=True)():
            return cached
        try:
            ret = {}
            code = cls.trim_program_id(code)
            program_info = SupportWavve.vod_programs_programid(code[2:])
            show = EntityShow(cls.site_name, code)
            show.title = program_info['programtitle']
            show.originaltitle = show.title
            show.sorttitle = show.title
            show.studio = cls.change_daum_channelname(program_info['channelname'])
            show.premiered = program_info['firstreleasedate']
            if show.premiered != '':
                show.year = int(show.premiered.split('-')[0])
            #logger.warning(program_info['closedate'])
            show.status = 1
            if isinstance((tmp := program_info.get('genretext')), str) and (genretext := tmp.strip()):
                show.genre.append(genretext)
            if isinstance(tag_list := (program_info.get('tags') or {}).get('list'), list):
                show.genre.extend(tag_text for tag in tag_list if (tag_text := tag.get('text')))
            if isinstance(tmp := program_info.get('nation'), str) and (nation := tmp.strip()):
                show.country.append(nation)
            if isinstance(tmp := program_info.get('targetage'), str) and (targetage := tmp.strip()):
                show.mpaa = mpaa_map.get(targetage)
            for item in program_info['programactors']['list']:
                actor = EntityActor(None)
                actor.name_org = item['text']
                show.actor.append(actor)
            show = show.as_dict()
            cls._apply_tv_by_program(show, program_info, all_episode=all_episode)
            ret['ret'] = 'success'
            ret['data'] = show
        except Exception as e:
            logger.exception(f"정보 탐색에 실패했습니다: {code=}")
            ret['ret'] = 'exception'
            ret['data'] = str(e)
        caching(lambda: ret, cache_key, cls.cache_expiry, cls.cache_enable)()
        return ret





class SiteWavveMovie(SiteWavve):
    module_char = 'M'
    site_char = 'W'


    @classmethod
    def search_api(cls, keyword):
        return SupportWavve.search_movie(keyword)

    @classmethod
    def info_api(cls, code):
        code = cls.trim_program_id(code)
        if code.startswith(cls.module_char + cls.site_char):
            code = code[2:]
        return SupportWavve.movie_contents_movieid(code)

    @classmethod
    def search(cls, keyword, year=1900):
        logger.debug(f'Wavve Movie search: {keyword=} {year=}')
        cache_key = f"wavve:movie:search:{encode_base64(keyword)}:{year}"
        if cached := caching(lambda: None, cache_key, cache_enable=cls.cache_enable, print_log=True)():
            return cached
        try:
            ret = {}
            search_list = cls.search_api(keyword)
            result_list = []
            if search_list:
                for idx, item in enumerate(search_list):
                    entity = EntitySearchItemMovie(cls.site_name)
                    #entity.code = cls.module_char + cls.site_char + item['event_list'][1]['url'].split('=')[1]
                    match = re.search('id=(?P<code>[^&\n]+)', item['event_list'][1]['url'])
                    if match:
                        entity.code = cls.module_char + cls.site_char + match.group('code')

                    entity.title = item['title_list'][0]['text']
                    entity.image_url = SiteUtil.normalize_url(item['thumbnail'])
                    entity.desc = u'Age: %s' % (item['age'])

                    if SiteUtil.compare(keyword, entity.title):
                        entity.score = 94
                    else:
                        entity.score = 80 - (idx*5)
                    result_list.append(entity.as_dict())
                result_list = sorted(result_list, key=lambda k: k['score'], reverse=True)
            if result_list:
                ret['ret'] = 'success'
                ret['data'] = result_list
            else:
                ret['ret'] = 'empty'
        except Exception as e:
            logger.exception(f"검색에 실패했습니다: {keyword=} {year=}")
            ret['ret'] = 'exception'
            ret['data'] = str(e)
        caching(lambda: ret, cache_key, cls.cache_expiry, cls.cache_enable)()
        return ret


    @classmethod
    def info(cls, code):
        logger.debug(f'Wavve Movie info: {code=}')
        cache_key = f"wavve:movie:info:{code[2:]}"
        if cached := caching(lambda: None, cache_key, cache_enable=cls.cache_enable, print_log=True)():
            return cached
        try:
            ret = {}
            code = cls.trim_program_id(code)
            entity = EntityMovie2(cls.site_name, code)
            entity.code_list.append(['wavve_id', code[2:]])
            wavve_data = cls.info_api(code)
            if wavve_data == None:
                return

            entity.title = wavve_data['title']
            try:
                tmp = wavve_data['origintitle'].split(',')
                entity.extra_info['title_en'] = tmp[0].strip()

            except: pass

            entity.country.append(wavve_data['country'])
            if wavve_data['country'] == u'한국':
                entity.originaltitle = entity.title
            else:
                entity.originaltitle = entity.extra_info['title_en']

            for item in wavve_data['genre']['list']:
                entity.genre.append(item['text'])

            try: entity.runtime = int(int(wavve_data['playtime']) / 60)
            except: pass
            for item in wavve_data['actors']['list']:
                actor = EntityActor('', site=cls.site_name)
                actor.name_org = item['text']
                entity.actor.append(actor)

            for item in wavve_data['directors']['list']:
                entity.director.append(item['text'])

            entity.art.append(EntityThumb(aspect='poster', value=SiteUtil.normalize_url(wavve_data['image']), site=cls.site_name, score=50))

            try: entity.ratings.append(EntityRatings(float(wavve_data['rating']), name=cls.site_name))
            except: pass
            entity.premiered = wavve_data['releasedate']
            try: entity.year = int(entity.premiered.split('-')[0])
            except: pass
            entity.plot = wavve_data['synopsis']
            try: entity.mpaa = movie_mpaa_map[wavve_data['targetage']]
            except: entity.mpaa = wavve_data['targetage']

            permission = SupportWavve.getpermissionforcontent(code[2:])
            if permission['action'] == 'stream':
                entity.extra_info['wavve_stream'] = {}
                entity.extra_info['wavve_stream']['drm'] = (wavve_data['drms'] != '')
                if entity.extra_info['wavve_stream']['drm'] == False:
                    entity.extra_info['wavve_stream']['plex'] = code
                entity.extra_info['wavve_stream']['kodi'] = 'plugin://metadata.sjva.movie/?action=play&code=%s' % code
            ret['ret'] = 'success'
            ret['data'] = entity.as_dict()
        except Exception as e:
            logger.exception(f"정보 탐색에 실패했습니다: {code=}")
            ret['ret'] = 'exception'
            ret['data'] = str(e)
        caching(lambda: ret, cache_key, cls.cache_expiry, cls.cache_enable)()
        return ret
