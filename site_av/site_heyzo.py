import json
import re
import unicodedata
from datetime import date
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from dateutil.parser import parse
from lxml import html
from io import BytesIO
from PIL import Image

from ..entity_av import EntityAVSearch
from ..entity_base import EntityActor, EntityExtra, EntityMovie, EntityRatings
from ..setup import logger
from .site_av_base import SiteAvBase

SITE_BASE_URL = 'https://www.heyzo.com'

class SiteHeyzo(SiteAvBase):
    site_name = 'heyzo'
    site_char = 'H'
    module_char = 'E'
    default_headers = SiteAvBase.base_default_headers.copy()

    _info_cache = {}

    @staticmethod
    def _rsc_records(tree):
        decoder = json.JSONDecoder()
        chunks = []
        push = re.compile(r'(?:^|;)\s*self\.__next_f\.push\(\s*', re.MULTILINE)
        for script in tree.xpath('//script/text()'):
            position = 0
            while match := push.search(script, position):
                position = match.end()
                try:
                    chunk, position = decoder.raw_decode(script, position)
                except ValueError:
                    continue
                if isinstance(chunk, list) and len(chunk) == 2 and chunk[0] == 1 and isinstance(chunk[1], str):
                    chunks.append(chunk[1])

        # JSON rows end at LF. Flight text rows carry a UTF-8 byte length instead.
        stream = ''.join(chunks).encode('utf-8')
        records = {}
        position = 0
        while position < len(stream):
            end = stream.find(b'\n', position)
            end = len(stream) if end < 0 else end
            key, separator, value = stream[position:end].partition(b':')
            row_start = position
            position = end + 1
            if not separator or not re.fullmatch(rb'[0-9a-fA-F]+', key):
                continue
            key = key.decode().lower()
            if text := re.match(rb'T([0-9a-fA-F]+),', value):
                start = row_start + len(key) + 1 + text.end()
                position = start + int(text[1], 16)
                if position > len(stream):
                    break
                records[key] = stream[start:position].decode('utf-8')
                continue
            try:
                records[key] = json.loads(value)
            except ValueError:
                continue
        return records

    @classmethod
    def _resolve_rsc(cls, value, records, seen=frozenset()):
        if not isinstance(value, str):
            return value
        if value.startswith('$$'):
            return value[1:]
        reference = re.fullmatch(r'\$([0-9a-fA-F]+)(?::(.+))?', value)
        if not reference:
            return value
        if value in seen:
            return None

        seen = seen | {value}
        node = cls._resolve_rsc(records.get(reference[1].lower()), records, seen)
        for part in (reference[2] or '').split(':') if reference[2] else ():
            if isinstance(node, dict):
                node = node.get(part)
            elif isinstance(node, list):
                if part == 'props' and len(node) > 3 and node[0] == '$':
                    node = node[3]
                elif part.isascii() and part.isdecimal() and len(part) < 10 and int(part) < len(node):
                    node = node[int(part)]
                else:
                    return None
            else:
                return None
            node = cls._resolve_rsc(node, records, seen)
        return node

    @classmethod
    def _find_movie(cls, records, code):
        roots = {id(record) for record in records.values() if isinstance(record, dict)}
        pending = list(reversed(list(records.values())))
        best = None
        best_score = (-1, -1)
        scenes_by_sequence = {}
        fields = ('name', 'name_en', 'monthly_start_date', 'actors', 'categories', 'movie_thumbnails', 'download')
        while pending:
            node = pending.pop()
            if isinstance(node, list):
                pending.extend(reversed(node))
            elif isinstance(node, dict):
                if 'sceneThumbnails' in node:
                    sequence = cls._resolve_rsc(node.get('movieSeq'), records)
                    scenes = cls._resolve_rsc(node['sceneThumbnails'], records)
                    if sequence is not None and isinstance(scenes, list) and scenes:
                        scenes_by_sequence.setdefault(str(sequence), scenes)
                movie = cls._resolve_rsc(node.get('movie'), records)
                candidates = (movie, node) if id(node) in roots else (movie,)
                for candidate in candidates:
                    if not isinstance(candidate, dict):
                        continue
                    movie_id = str(candidate.get('movie_id', ''))
                    if not movie_id.isascii() or not movie_id.isdecimal() or movie_id.zfill(4) != code:
                        continue
                    detail = cls._resolve_rsc(candidate.get('detail'), records)
                    if not isinstance(detail, dict) and not any(field in candidate for field in fields):
                        continue
                    score = (isinstance(detail, dict), sum(field in candidate for field in fields))
                    if score > best_score:
                        best, best_score = candidate, score
                pending.extend(reversed(list(node.values())))
        if best is None:
            return None, ()
        sequence = cls._resolve_rsc(best.get('movie_seq'), records)
        return best, scenes_by_sequence.get(str(sequence), ())

    @staticmethod
    def _text(value):
        return unicodedata.normalize('NFKC', value).strip() if isinstance(value, str) else ''

    @classmethod
    def _release_date(cls, value):
        value = cls._text(value).removeprefix('$D')
        numeric = (re.match(r'^(\d{4})-(\d{2})-(\d{2})(?=$|[Tt\s~～〜–])', value)
                   or re.match(r'^(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日', value))
        english = re.match(r'^[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4}\b', value)
        try:
            if numeric:
                return date(*(int(part) for part in numeric.groups())).isoformat()
            if english:
                return parse(english[0]).date().isoformat()
        except (ValueError, OverflowError):
            pass
        return None

    @classmethod
    def _labeled_values(cls, body, labels):
        for label in body.xpath('.//span | .//dt'):
            text = cls._text(label.text_content()).rstrip(': ').casefold()
            if text not in labels:
                continue
            value = cls._text(label.tail)
            if value:
                yield value
            elif (sibling := label.getnext()) is not None:
                yield cls._text(sibling.text_content())

    @staticmethod
    def _page_url(base_url, value):
        if not isinstance(value, str) or not value.strip():
            return ''
        try:
            value = urljoin(base_url, value.strip())
            parsed = urlsplit(value)
        except ValueError:
            return ''
        return value if parsed.scheme in ('http', 'https') and parsed.hostname else ''

    @classmethod
    def _objects(cls, value, records):
        values = cls._resolve_rsc(value, records)
        if isinstance(values, list):
            for value in values:
                obj = cls._resolve_rsc(value, records)
                if isinstance(obj, dict):
                    yield obj

    @staticmethod
    def _link_id(href, kind):
        parsed = urlsplit(href)
        if kind in ('actor', 'category'):
            match = re.fullmatch(rf'/listpages/{kind}_(\d+)_\d+(?:\.html)?/?', parsed.path, re.I)
            if match:
                return match[1]
        query = {key.casefold().replace('_', ''): values for key, values in parse_qs(parsed.query).items()}
        for key in (kind + 'id', kind):
            values = query.get(key)
            if values and len(values) == 1:
                return values[0]
        segment = 'categor(?:y|ies)' if kind == 'category' else f'{kind}s?'
        match = re.search(rf'/{segment}/([^/]+)/?$', parsed.path, re.I)
        return match[1] if match else None

    @classmethod
    def _actors(cls, movie, records, links):
        actors = []
        for actor in cls._objects(movie.get('actors'), records):
            actor_id = cls._resolve_rsc(actor.get('actor_id'), records)
            name_en = cls._text(cls._resolve_rsc(actor.get('actor_name_en'), records))
            name = cls._text(cls._resolve_rsc(actor.get('actor_name'), records)) or name_en
            if not name:
                continue
            identifiers = {}
            if isinstance(actor_id, (int, str)) and not isinstance(actor_id, bool) and str(actor_id).strip():
                identifiers['site_actor_id'] = str(actor_id)
            for label, href, _ in links:
                linked = cls._link_id(href, 'actor')
                if linked and linked == identifiers.get('site_actor_id'):
                    identifiers['site_actor_url'] = href
                    break
                if (linked is None and label.casefold() in {name.casefold(), name_en.casefold()}
                        and re.search(r'/actors?(?:/|$)', urlsplit(href).path, re.I)):
                    identifiers['site_actor_url'] = href
                    break
            actors.append({'name_org': name, 'name_en': name_en, 'extra_info': identifiers})
        return actors

    @classmethod
    def _display_genres(cls, movie, records, links):
        names, ids = {}, {}
        for collection, kind in (('categories', 'category'), ('attributes', 'attribute')):
            for row in cls._objects(movie.get(collection), records):
                name = cls._text(cls._resolve_rsc(row.get(f'{kind}_name'), records))
                name_en = cls._text(cls._resolve_rsc(row.get(f'{kind}_name_en'), records))
                if name or name_en:
                    for label in (name, name_en):
                        if label:
                            names[label.casefold()] = name
                    if row.get(f'{kind}_id') is not None:
                        ids[kind, str(row[f'{kind}_id'])] = name

        genres = []
        for label, href, is_tag in links:
            if not label or cls._link_id(href, 'actor') is not None:
                continue
            keys = [(kind, cls._link_id(href, kind)) for kind in ('category', 'attribute')]
            for key in keys:
                if key in ids:
                    genres.append(ids[key] or label)
                    break
            else:
                if label.casefold() in names or is_tag or any(identifier is not None for _, identifier in keys):
                    genres.append(names.get(label.casefold()) or label)
        return list(dict.fromkeys(genres))

    @classmethod
    def _images(cls, tree, movie, records, links, base_url, scene_thumbnails):
        image_urls = tree.xpath('//meta[@property="og:image" or @property="og:image:secure_url"]/@content')
        image_urls.extend(tree.xpath('//main//video/@poster'))
        landscape = next((url for value in image_urls if (url := cls._page_url(base_url, value))), '')
        posters, gallery = [], []
        for entry in cls._objects(scene_thumbnails, records):
            if url := cls._page_url(base_url, cls._resolve_rsc(entry.get('imageUrl'), records)):
                gallery.append(url)
        thumbnails = cls._resolve_rsc(movie.get('movie_thumbnails'), records)
        for item in thumbnails if isinstance(thumbnails, list) else ():
            item = cls._resolve_rsc(item, records)
            if isinstance(item, str):
                if url := cls._page_url(base_url, item):
                    gallery.append(url)
                continue
            if not isinstance(item, dict):
                continue
            value = next((item[key] for key in
                          ('original_url', 'image_url', 'thumbnail_url', 'file_url', 'url', 'src', 'path')
                          if isinstance(item.get(key), str) and item[key]), '')
            url = cls._page_url(base_url, cls._resolve_rsc(value, records))
            if not url:
                continue
            role = cls._text(item.get('type') or item.get('role') or item.get('thumbnail_type')).casefold()
            if role in ('poster', 'portrait', 'vertical'):
                posters.append(url)
            elif role in ('main', 'landscape', 'cover', 'player'):
                landscape = landscape or url
            else:
                gallery.append(url)
        gallery.extend(href for _, href, _ in links
                       if '/gallery/' in urlsplit(href).path.lower()
                       and re.search(r'\.(?:jpe?g|png|webp|avif)$', urlsplit(href).path, re.I))
        gallery = [url for url in dict.fromkeys(gallery) if url != landscape and url not in posters]
        return posters, landscape, gallery[:5]

    @classmethod
    def _duration(cls, movie, records, body):
        def seconds(value):
            value = cls._text(value)
            match = re.fullmatch(r'(?:(?:\$D)?1970-01-01T)?(\d{1,2}):([0-5]\d):([0-5]\d)(?:\.\d+)?Z?', value)
            if match:
                hours, minutes, secs = map(int, match.groups())
                return hours * 3600 + minutes * 60 + secs
            return None

        download = cls._resolve_rsc(movie.get('download'), records)
        download = download if isinstance(download, dict) else {}
        whole = {duration for item in cls._objects(download.get('whole'), records)
                 if (duration := seconds(cls._resolve_rsc(item.get('duration'), records))) is not None}
        if len(whole) == 1:
            return whole.pop() // 60
        for value in cls._labeled_values(body, {'再生時間', '収録時間', 'runtime', 'duration'}):
            if (duration := seconds(value)) is not None:
                return duration // 60
        files = list(cls._objects(movie.get('movie_files'), records))
        if not whole and not cls._resolve_rsc(download.get('split'), records) and len(files) == 1:
            duration = seconds(cls._resolve_rsc(files[0].get('duration'), records))
            if duration is not None:
                return duration // 60
        return None

    @classmethod
    def _rating(cls, detail, body):
        try:
            score = float(detail['rv_score'])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        if isinstance(detail['rv_score'], bool) or not score >= 0:
            return None
        displayed = list(cls._labeled_values(body, {'評価', '作品評価', 'rating', 'score'}))
        labeled = body.xpath('.//*[@aria-label][not(ancestor-or-self::*[@hidden or @aria-hidden="true"])]')
        displayed.extend(element.get('aria-label') for element in labeled)
        scales = set()
        for value in displayed:
            match = re.fullmatch(
                r'(?:rating\s*:?\s*|評価\s*:?\s*)?(\d+(?:\.\d+)?)\s*(?:/|out of)\s*(\d+)(?:\s*(?:stars?|点))?',
                cls._text(value), re.I)
            if match and float(match[1]) == score and int(match[2]) > 0 and score <= int(match[2]):
                scales.add(int(match[2]))
        for element in labeled:
            stars = re.fullmatch(r'(\d+(?:\.\d+)?)\s+stars?', cls._text(element.get('aria-label')), re.I)
            if not stars:
                continue
            scale = len(element.xpath('.//svg'))
            if scale == 0 or score > scale or float(stars[1]) > scale:
                continue
            # The star label may be rounded more coarsely than the adjacent displayed score.
            sibling = element.getnext()
            shown = re.fullmatch(r'\d+(?:\.\d+)?', cls._text(sibling.text)) if sibling is not None else None
            if shown:
                value = shown[0]
                if round(score, len(value.partition('.')[2])) == float(value):
                    scales.add(scale)
            elif float(stars[1]) == score:
                scales.add(scale)
        if len(scales) == 1:
            return score, scales.pop()
        return None

    @classmethod
    def _load_movie(cls, code):
        url = f'{SITE_BASE_URL}/movie/{code}'
        response = cls.get_response(url)
        if response is None or response.status_code != 200 or not response.text.strip():
            return None
        tree = html.fromstring(response.text)
        records = cls._rsc_records(tree)
        movie, scene_thumbnails = cls._find_movie(records, code)
        if movie is None:
            return None

        final_url = getattr(response, 'url', None) or url
        canonical = tree.xpath('//link[contains(concat(" ", normalize-space(@rel), " "), " canonical ")]/@href')
        info_url = cls._page_url(final_url, canonical[0]) if canonical else final_url
        parsed = urlsplit(info_url)
        if (parsed.hostname not in ('www.heyzo.com', 'heyzo.com')
                or not parsed.path.rstrip('/').endswith(f'/movie/{code}')):
            info_url = final_url

        body = next(iter(tree.xpath('//main | //body[not(.//main)]')), tree)
        links = []
        genre_links = []
        elements = body.xpath('.//*[self::a[@href] or @data-category-id or @data-attribute-id or '
                              'self::span[not(*) and not(ancestor::a)]]'
                              '[not(ancestor-or-self::*[self::nav or self::header or self::footer or '
                              'self::aside or @hidden or @aria-hidden="true"])]')
        tag_rows = {element.getparent() for element in elements
                    if element.tag == 'span' and cls._text(element.text_content()).casefold() in {'タグ', 'tags'}}
        for element in elements:
            label = cls._text(element.text_content())
            href = cls._page_url(info_url, element.get('href'))
            if href:
                is_tag = 'tag' in element.get('rel', '').lower().split()
            else:
                kind = 'category' if element.get('data-category-id') else 'attribute'
                if identifier := element.get(f'data-{kind}-id'):
                    href, is_tag = '?' + urlencode({kind: identifier}), True
                elif element.tag == 'span' and label:
                    is_tag = False
                else:
                    continue
            links.append((label, href, is_tag))
            if not tag_rows or any(parent in tag_rows for parent in element.iterancestors()):
                parsed_link = urlsplit(href)
                # Visible search keywords are independent of the raw attributes on the movie.
                is_keyword = (bool(tag_rows) and re.fullmatch(r'/list/search/\d+/?', parsed_link.path)
                              and bool(parse_qs(parsed_link.query).get('q')))
                genre_links.append((label, href, is_tag or is_keyword))

        def resolve(value):
            return cls._resolve_rsc(value, records)

        detail = resolve(movie.get('detail'))
        detail = detail if isinstance(detail, dict) else {}
        premiered = cls._release_date(resolve(movie.get('monthly_start_date')))
        if not premiered:
            for value in cls._labeled_values(body, {'配信日', '配信期間', 'release date'}):
                premiered = cls._release_date(value)
                if premiered:
                    break
        posters, landscape, gallery = cls._images(tree, movie, records, links, info_url, scene_thumbnails)
        memo = cls._text(resolve(detail.get('memo')))
        return {
            'info_url': info_url,
            'title': cls._text(resolve(movie.get('name'))) or cls._text(resolve(movie.get('name_en'))),
            'premiered': premiered,
            'year': int(premiered[:4]) if premiered else None,
            'plot': cls.A_P(memo) if memo else '',
            'actors': cls._actors(movie, records, links),
            'genres': cls._display_genres(movie, records, genre_links),
            'posters': posters,
            'landscape': landscape,
            'gallery': gallery,
            'runtime': cls._duration(movie, records, body),
            'rating': cls._rating(detail, body),
        }

    @classmethod
    def search(cls, keyword, manual=False):
        try:
            parsed_code = cls._parse_ui_code_uncensored(keyword)
            match = re.search(r'(\d{4})', parsed_code, re.I) if parsed_code else None
            if not match:
                return {'ret': 'success', 'data': []}
            code = match[1]
            movie = cls._load_movie(code)
            if movie is None:
                return {'ret': 'success', 'data': []}
            cls._info_cache[code] = movie

            item = EntityAVSearch(cls.site_name)
            item.code = cls.module_char + cls.site_char + code
            item.ui_code = parsed_code if 'HEYZO' in parsed_code.upper() else f'HEYZO-{code}'
            item.score = 100 if 'heyzo' in keyword.lower() or manual else 90
            item.title = movie['title'] or item.ui_code
            item.year = movie['year'] or 0
            item.image_url = movie['landscape']
            item.title_ko = item.title
            if manual:
                item.title_ko = "(현재 인터페이스에서는 번역을 제공하지 않습니다) " + item.title
                try:
                    if cls.config.get('use_proxy') and item.image_url:
                        item.image_url = cls.make_image_url(item.image_url)
                except Exception as error:
                    logger.error("[%s] Image processing error in manual search: %s", cls.site_name, error)
            return {'ret': 'success', 'data': [item.as_dict()]}
        except Exception as error:
            logger.exception("[%s] Search failed", cls.site_name)
            return {'ret': 'exception', 'data': str(error)}

    @classmethod
    def info(cls, code, extra_opts=None, **kwargs):
        opts = dict(extra_opts or {})
        opts.update(kwargs)

        ret = {}
        try:
            entity_obj = cls.__info(code, extra_opts=opts)
            if entity_obj:
                entity_result_val_final = entity_obj.as_dict()
                if hasattr(entity_obj, 'original') and entity_obj.original:
                    entity_result_val_final['original'] = entity_obj.original
                if hasattr(entity_obj, 'extra_info') and entity_obj.extra_info:
                    entity_result_val_final['extra_info'] = entity_obj.extra_info

                ret['ret'] = 'success'
                ret['data'] = entity_result_val_final
            else:
                ret['ret'] = 'error'
                ret["data"] = f"Failed to get heyzo info for {code}"
        except Exception as e:
            ret['ret'] = 'exception'
            ret['data'] = str(e)
            logger.exception(f"heyzo info error: {e}")
        return ret


    @classmethod
    def _select_poster(cls, movie):
        landscape, gallery = movie['landscape'], movie['gallery']
        image_headers = cls.default_headers.copy()
        image_headers['User-Agent'] = 'Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1'
        for url in gallery:
            try:
                response = cls.get_response(url, stream=True, timeout=3, headers=image_headers)
                if response is not None and response.status_code == 200:
                    with Image.open(BytesIO(response.content)) as image:
                        if image.height > image.width:
                            return url
            except Exception:
                continue

        if cls.config.get('use_smart_crop'):
            for url in ([landscape] if landscape else []) + gallery:
                try:
                    response = cls.get_response(url, stream=True, timeout=5, headers=image_headers)
                    if response is not None and response.status_code == 200:
                        with Image.open(BytesIO(response.content)) as image:
                            cropped = cls._smart_crop_image(image)
                            if cropped:
                                temp_path = cls.save_pil_to_temp(cropped)
                                if temp_path:
                                    return temp_path
                except Exception:
                    continue
        return cls.select_portrait_source(movie['posters'])

    @classmethod
    def __info(cls, code, extra_opts=None, **kwargs):
        opts = dict(extra_opts or {})
        opts.update(kwargs)
        skip_trans = opts.get('skip_trans', False)

        code_part = code[2:]
        movie = cls._info_cache.pop(code_part, None)
        if movie is None:
            movie = cls._load_movie(code_part)
        if movie is None:
            return None

        entity = EntityMovie(cls.site_name, code)
        entity.country = [u'일본']; entity.mpaa = u'청소년 관람불가'
        entity.thumb = []; entity.fanart = []; entity.extras = []; entity.ratings = []
        entity.tag = ['HEYZO']; entity.genre = []; entity.actor = []
        entity.original = {}
        entity.extra_info['info_url'] = movie['info_url']

        entity.ui_code = cls._parse_ui_code_uncensored(f'heyzo-{code_part}') or f'HEYZO-{code_part}'
        entity.title = entity.originaltitle = entity.sorttitle = entity.ui_code.upper()
        entity.label = "HEYZO"

        cleaned_title = movie['title']
        entity.original['title'] = entity.originaltitle
        entity.original['tagline'] = cleaned_title
        if skip_trans:
            entity.tagline = cleaned_title
        else:
            cls.queue_translation(entity, 'tagline', cleaned_title)
        entity.premiered = movie['premiered']
        entity.year = movie['year']
        entity.runtime = movie['runtime']
        if movie['rating'] is not None:
            score, scale = movie['rating']
            entity.ratings.append(EntityRatings(score, max=scale, name=cls.site_name))

        entity.original['thumb'] = {
            'poster': next(iter(movie['posters']), ''),
            'landscape': movie['landscape'],
        }
        raw_image_urls = {
            'poster': cls._select_poster(movie),
            'pl': movie['landscape'] or None,
            'arts': movie['gallery'],
        }

        entity.actor = [EntityActor(**actor) for actor in movie['actors']]
        if movie['genres']:
            entity.original['genre'] = movie['genres']
            entity.genre = [cls.get_translated_tag(genre) for genre in movie['genres']]

        raw_plot = movie['plot']
        if raw_plot:
            entity.original['plot'] = raw_plot
            if skip_trans:
                entity.plot = raw_plot
            else:
                cls.queue_translation(entity, 'plot', raw_plot)
        else:
            entity.plot = ''

        entity.studio = 'HEYZO'
        entity.original['studio'] = 'HEYZO'

        # 부가영상 or 예고편
        if cls.config.get('use_extras'):
            try:
                raw_sample_url = f'https://m.heyzo.com/contents/3000/{code_part}/sample.mp4'
                if not hasattr(entity, 'original') or entity.original is None:
                    entity.original = {}
                entity.original['extras'] = [{
                    'content_url': raw_sample_url,
                    'content_type': 'trailer'
                }]

                video_url = cls.make_video_url(raw_sample_url)
                if video_url:
                    trailer_title = entity.tagline or entity.ui_code
                    entity.extras.append(EntityExtra('trailer', trailer_title, 'mp4', video_url))
            except Exception as e:
                logger.error(f"[{cls.site_name}] Trailer processing error: {e}")

        try:
            entity = cls.process_image_data(entity, raw_image_urls, None, extra_opts=opts)
        except Exception:
            logger.exception("[%s] 이미지 처리 위임 실패: %s", cls.site_name, code)
        cls.finish_translation_work(entity)

        return entity
