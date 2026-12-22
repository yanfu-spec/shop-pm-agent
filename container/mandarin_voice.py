"""Prepare standard Mandarin tones and keep meeting acronyms in the same voice."""

from datetime import date
from functools import cache
import re
from unicodedata import normalize

import cn2an
import jieba
import jieba.posseg as posseg
from misaki.tone_sandhi import ToneSandhi
from misaki.zh import ZHG2P
from pypinyin import Style, lazy_pinyin, load_phrases_dict

CLOCK = re.compile(r'(?<![\d:/])([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?(?![\d:/])')
ISO_DAY = re.compile(r'(?<![\d-])\d{4}-\d{2}-\d{2}(?![\d-])')
INITIALISM = re.compile(r'(?<![A-Za-z0-9])(?:A/B|ABT|AB|PRD|MY|PH|SG|TH|VN|BR|ID|TW|GMV|OPU|KSP|PIC|SDK|CUI|MPI)(?![A-Za-z0-9])')
SPOKEN_TERMS = re.compile(r'(?<![A-Za-z0-9])(?:Shop\s+Page(?![A-Za-z0-9])|PRD(?![A-Za-z0-9])|A\s*/?\s*B\s*(?:测试|實驗|实验))', re.I)
MARKETS = {'MY': '马来西亚', 'PH': '菲律宾', 'SG': '新加坡', 'TH': '泰国', 'VN': '越南',
           'BR': '巴西', 'ID': '印尼', 'TW': '台湾'}
MARKET_CODE = '(?:' + '|'.join(MARKETS) + ')'
TEST_GROUP_NAME = re.compile(r'(?<![A-Za-z0-9])([TC])([1-9])\s*组')
TEST_GROUP = re.compile(r'(?<![A-Za-z0-9])([TC])([1-9])(?![A-Za-z0-9])')
CHINESE_DIGITS = '零一二三四五六七八九'
LANGUAGE_RUNS = re.compile(r"([A-Za-z '-]*[A-Za-z][A-Za-z '-]*)|([^A-Za-z]+)")
HAN_RUNS = re.compile(r'[\u3400-\u9fff]+|[^\u3400-\u9fff]+')
HAN = re.compile(r'[\u3400-\u9fff]')


def spoken_chinese(text):
    text = normalize('NFKC', text)

    def read_day(match):
        try:
            day = date.fromisoformat(match[0])
        except ValueError:
            return match[0]
        return f'{day.year}年{day.month}月{day.day}日'

    def clock_part(value):
        if value == '00':
            return '零'
        return '零' + value[1:] if value.startswith('0') else value

    def read_clock(match):
        hour, minute, second = match.groups()
        reading = f'{int(hour)}点'
        if second is not None:
            return reading + clock_part(minute) + '分' + clock_part(second) + '秒'
        return reading + (clock_part(minute) + '分' if minute != '00' else '整')

    text = ISO_DAY.sub(read_day, text)
    text = CLOCK.sub(read_clock, text)
    text = re.sub(r'(?<=[%分整])\s*[–—~−-]\s*(?=[0-9])', '到', text)
    text = SPOKEN_TERMS.sub(lambda match: ('店铺页' if match[0].casefold().startswith('shop') else
                                          '产品需求文档' if match[0].casefold() == 'prd' else '对照实验'), text)
    text = re.sub(rf'([在于])\s*({MARKET_CODE})(?![A-Za-z0-9])',
                  lambda match: match[1] + MARKETS[match[2]], text)
    text = re.sub(rf'(?<![A-Za-z0-9])({MARKET_CODE})\s*市场', lambda match: MARKETS[match[1]] + '市场', text)
    text = TEST_GROUP_NAME.sub(lambda match: ('实验' if match[1] == 'T' else '对照') +
                               CHINESE_DIGITS[int(match[2])] + '组', text)
    text = INITIALISM.sub(lambda match: ' '.join(match[0].replace('/', '')), text)
    return TEST_GROUP.sub(lambda match: f'{match[1]} {CHINESE_DIGITS[int(match[2])]}号', text)


@cache
def load_meeting_pronunciations():
    corrections = {'重做': ('chóng', 'zuò'), '长时间': ('cháng', 'shí', 'jiān')}
    load_phrases_dict({word: [[syllable] for syllable in pinyin] for word, pinyin in corrections.items()})
    for word in corrections:
        jieba.add_word(word)


class MandarinPronunciation:
    def __init__(self, english_phonemes):
        self._english = english_phonemes
        self._tones = ToneSandhi()
        load_meeting_pronunciations()

    def phonemes(self, text):
        text = ZHG2P.map_punctuation(cn2an.transform(spoken_chinese(text), 'an2cn'))
        phones = []
        for english, rest in LANGUAGE_RUNS.findall(text):
            phones.append(self._english(english.strip()) if english else self._mandarin(rest))
        return ' '.join(' '.join(phones).replace(chr(815), '').split())

    def _mandarin(self, text):
        output = []
        for run in HAN_RUNS.findall(text):
            if not HAN.match(run):
                output.append(run)
                continue
            words = self._tones.pre_merge_for_modify(posseg.lcut(run))
            for word, part_of_speech in words:
                syllables = lazy_pinyin(word, style=Style.TONE3, neutral_tone_with_five=True)
                tuned = self._tones.modified_tone(word, part_of_speech, syllables)
                output.append(''.join(ZHG2P.py2ipa(syllable) for syllable in tuned))
        return ' '.join(output)
