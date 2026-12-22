"""Small speech chunks preserve text while allowing early local TTS playback."""
import re

_MANDARIN = re.compile(r'[\u3400-\u9fff]')
_PAUSE = re.compile(r'(?<!\d)[，,](?!\d)|[；。！？]')
_NUMBER = re.compile(r'[+−-]?\d+(?:[.,:：/-]\d+)*(?:\s?[%％‰年月日时分秒万亿倍人天])?')
_SENTENCE = re.compile(r'(?<=[。！？；!?;])|(?<=\.)\s+')
_LANGUAGE_RUN = re.compile(r'[A-Za-z][A-Za-z0-9\s\x27’.,:;!?/%％‰_+-]*|[^A-Za-z]+')


def _mandarin_chunks(sentence, opening, preserve_clauses):
    while sentence:
        if preserve_clauses:
            limit = 26 if opening else 54
        else:
            limit = 20 if opening else 32
        # Start at a real clause break. When there is none, keep a normal sentence intact.
        last_pause = len(sentence) - 7 if preserve_clauses else len(sentence)
        end = max((match.end() for match in _PAUSE.finditer(sentence[:limit])
                   if 8 <= match.end() <= last_pause), default=0)
        if len(sentence) <= limit and not (preserve_clauses and opening and end):
            yield sentence
            return
        if not end and preserve_clauses and len(sentence) <= 54:
            yield sentence
            return
        if not end and preserve_clauses:
            import jieba

            end = max((stop for _, _, stop in jieba.tokenize(sentence[:70]) if 8 <= stop <= 54), default=54)
        end = end or limit
        for number in _NUMBER.finditer(sentence):
            if number.start() < end < number.end():
                end = number.start() if number.start() >= 8 else number.end()
                break
        yield sentence[:end]
        sentence = sentence[end:]
        opening = False


def _english_chunks(sentence, opening):
    words = re.findall(r'\S+\s*', sentence)
    first = 8 if opening else 16
    if words:
        yield ''.join(words[:first])
    for start in range(first, len(words), 16):
        yield ''.join(words[start:start+16])


def speech_pieces(text, *, mixed_mandarin=False):
    opening = True
    language_runs = [text] if mixed_mandarin else _LANGUAGE_RUN.findall(text)
    for run in language_runs:
        for sentence in _SENTENCE.split(run):
            if not sentence.strip():
                continue
            if _MANDARIN.search(sentence):
                yield from _mandarin_chunks(sentence, opening, mixed_mandarin)
            else:
                yield from _english_chunks(sentence, opening)
            if re.search(r'[A-Za-z0-9\u3400-\u9fff]', sentence):
                opening = False
