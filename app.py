import base64
import html
import json
import os
import random
import re
import urllib.error
import urllib.parse
import urllib.request

import anthropic
import streamlit as st
import streamlit.components.v1 as components
from spellchecker import SpellChecker

from homophones import SENTENCES

# Same folder practice.py uses, so lists are shared between the two apps
LISTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lists")
os.makedirs(LISTS_DIR, exist_ok=True)

# In a list file, words after this line are vocabulary words
VOCAB_HEADER = "[Vocabulary]"

# Older lists with typed example sentences start with this line; its "word<tab>sentence" lines are
# spelling words. Those sentences are no longer used: Claude writes them when a test starts.
SPELLING_HEADER = "[Spelling]"


@st.cache_resource
def get_spellchecker():
    return SpellChecker()


spell = get_spellchecker()

# Small words that can stay lowercase inside a name, like "Gulf of Mexico"
JOINING_WORDS = {"of", "the", "and", "de", "la", "du"}

# Abbreviations that start names, like "St. Louis" or "Mt. Everest"
ABBREVIATIONS = {"st.", "mt.", "ft.", "pt.", "mr.", "mrs.", "ms.", "dr."}


def letter_mistakes(a, b):
    # Counts wrong, missing, extra, or swapped letters needed to turn a into b
    prev2, prev = None, list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[-1]


def close_enough(answer, word):
    # True when the answer has at most two letter mistakes, e.g. "valient" for "valiant" (case is ignored)
    a, b = " ".join(answer.lower().split()), word.lower()
    return letter_mistakes(a, b) <= 2


def check_entry(entry):
    # Returns a problem message, or None if every word in the entry is spelled correctly
    parts = entry.split()
    if not parts:
        return "Please enter a word."
    # Entries with more than one word must be proper nouns, e.g. "Mediterranean Sea"
    is_name = all(p[0].isupper() for p in parts if p.lower() not in JOINING_WORDS)
    if len(parts) > 1 and not is_name:
        return "Entries with more than one word must be names, with each word capitalized (like Mediterranean Sea)."
    misspelled = [p for p in parts if p.lower() not in ABBREVIATIONS and not spell.known([p])]
    # Place names like "Los Angeles" use words the spell checker doesn't know, so look the whole name up instead
    if misspelled and is_name and len(parts) > 1 and is_known_name(entry):
        misspelled = []
    if misspelled:
        return f"Not real words: {', '.join(misspelled)}. Please check the spelling."
    return None


@st.cache_data(show_spinner=False)
def wiktionary_has(entry):
    # True/False when Wiktionary gives a clear answer (cached); other errors are raised so they're retried later
    try:
        fetch_definition(entry)
        return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise


def is_known_name(entry):
    # If the lookup can't run (no internet), the name is accepted rather than blocking the list
    try:
        return wiktionary_has(entry)
    except Exception:
        return True


@st.cache_data(show_spinner=False)
def fetch_definition(word):
    # Wiktionary's definition API; it asks apps to identify themselves with a User-Agent.
    # Errors are raised rather than returned, so a failed lookup isn't cached and can be retried.
    request = urllib.request.Request(
        "https://en.wiktionary.org/api/rest_v1/page/definition/" + urllib.parse.quote(word),
        headers={"User-Agent": "SpellingPractice/1.0 (https://github.com/J-Man111/spelling-practice)"})
    with urllib.request.urlopen(request, timeout=5) as response:
        entries = json.load(response).get("en", [])
    for entry in entries:
        for item in entry.get("definitions", []):
            # Definitions come as HTML with links; keep just the text
            text = html.unescape(re.sub(r"<[^>]+>", "", item.get("definition", ""))).strip()
            if text:
                return text
    return ""


@st.cache_data(show_spinner=False)
def fetch_mw_definition(word, key, dictionary):
    # Merriam-Webster's API; the key only works with the dictionary it was registered for
    url = (f"https://www.dictionaryapi.com/api/v3/references/{dictionary}/json/"
           f"{urllib.parse.quote(word)}?key={urllib.parse.quote(key)}")
    with urllib.request.urlopen(url, timeout=5) as response:
        entries = json.load(response)
    # A word that isn't found comes back as a list of suggested spellings (plain strings)
    for entry in entries:
        if isinstance(entry, dict) and entry.get("shortdef"):
            return entry["shortdef"][0]
    return ""


def built_in_sentences(word):
    # Sentences from homophones.py written for common sound-alike words; only used when Claude can't
    # be reached. Returns "" for words that have none.
    return SENTENCES.get(word.lower().replace("’", "'"), "")


def get_secret(name, default=""):
    # Secrets live in .streamlit/secrets.toml locally, or in the app's settings on Streamlit Cloud
    try:
        return st.secrets.get(name, default)
    except Exception:
        return default


SENTENCE_INSTRUCTIONS = """You write example sentences for a child's spelling test. The child hears \
each word read aloud, sees your sentence with the word blanked out, and types the spelling.

You get the whole spelling list. For every word, write one short sentence (two at most) that:
- uses the word exactly once, spelled exactly as given (same letters, same capitals, no added \
endings like -s or -ed), because that is the part that gets blanked out;
- gives enough clues that, once the app blanks the word out, someone who knows what the word means \
could work out which word goes in the blank from the sentence alone, without hearing it. The word \
should be the only natural fit: for wolf, "The wolf howled at the moon all night" works, but "I saw \
a wolf today" doesn't, because many words could replace wolf there. This matters most for words that \
sound like another word (weather / whether, their / there / they're): the sound-alike must not fit;
- never contains another word from the list that sounds the same, and never gives away the spelling \
(no spelled-out letters, no hints about how it's written);
- uses simple, everyday words a child of about 8 to 12 understands.

Write the word itself in each sentence, never a blank or underscores: the app blanks it out by itself.
Return every word from the list, spelled exactly as given."""

SENTENCE_SCHEMA = {
    "type": "object",
    "properties": {
        "sentences": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"word": {"type": "string"}, "sentence": {"type": "string"}},
                "required": ["word", "sentence"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["sentences"],
    "additionalProperties": False,
}


@st.cache_resource
def sentence_versions():
    # How many times each list's sentences have been rewritten with "Write new sentences". It's part of
    # claude_sentences' arguments, so a new number means a new request instead of the kept sentences.
    # Shared by everyone using the app, so the next test anyone starts uses the new sentences.
    return {}


@st.cache_data(show_spinner=False)
def claude_sentences(words, version=0):
    # Asks Claude for an example sentence for each spelling word in one request, so it sees the whole
    # list (and which words in it sound alike). Each request starts fresh, with nothing from earlier
    # sentences. Kept for later tests of the same list (see sentence_versions for version); errors are
    # raised rather than returned, so a failed request isn't kept and is tried again next time.
    key = get_secret("ANTHROPIC_API_KEY")
    client = anthropic.Anthropic(api_key=key) if key else anthropic.Anthropic()
    response = client.messages.create(
        # Haiku is the cheapest model, and writing simple sentences is an easy job for it
        model="claude-haiku-5-5",
        max_tokens=16000,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SENTENCE_SCHEMA}},
        system=SENTENCE_INSTRUCTIONS,
        messages=[{"role": "user", "content": "Spelling list:\n" + "\n".join(words)}],
    )
    if response.stop_reason != "end_turn":
        raise RuntimeError(f"Claude stopped early ({response.stop_reason})")
    text = "".join(block.text for block in response.content if block.type == "text")
    by_word = {w.lower(): w for w in words}
    sentences = {}
    for item in json.loads(text)["sentences"]:
        word = by_word.get(item["word"].strip().lower())
        sentence = " ".join(item["sentence"].split())
        if word and hide_word(sentence, word) == sentence:
            # A sentence written with a blank already in it gets the word put back into the blank
            sentence = re.sub(r"_{2,}", lambda _: word, sentence, count=1)
        # Only keep sentences that really contain the word, so the blank is where the word goes
        if word and hide_word(sentence, word) != sentence:
            sentences[word] = sentence
    return sentences


def example_sentences(words, rewrite=False):
    # Claude's sentence for each word; if Claude can't be reached, the built-in sentences for common
    # sound-alike words are used instead, and state.notice says why. With rewrite, the kept sentences
    # are set aside and Claude writes new ones.
    key = tuple(words)
    versions = sentence_versions()
    if rewrite:
        versions[key] = versions.get(key, 0) + 1
    try:
        with st.spinner("Claude is writing example sentences..."):
            written = claude_sentences(key, versions.get(key, 0))
    except Exception as e:
        written = {}
        state.notice = f"Claude couldn't write the example sentences: {e}."
        if not get_secret("ANTHROPIC_API_KEY"):
            state.notice += " Add ANTHROPIC_API_KEY to the app's secrets."
    return {w: s for w in words if (s := written.get(w) or built_in_sentences(w))}


def look_up_definition(word):
    # Uses Merriam-Webster if a key is set up, otherwise Wiktionary.
    # Returns "" if the word isn't found or the site can't be reached.
    mw_key = get_secret("MW_API_KEY")
    mw_dictionary = get_secret("MW_DICTIONARY", "collegiate")
    for attempt in (word, word.lower()):
        try:
            if mw_key:
                definition = fetch_mw_definition(attempt, mw_key, mw_dictionary)
            else:
                definition = fetch_definition(attempt)
        except Exception:
            definition = ""
        if definition:
            return definition
    return ""


# Where lists are kept. On Streamlit Cloud the app's own files are wiped whenever it restarts, so if
# GITHUB_TOKEN and GITHUB_REPO are set in the secrets, lists are kept in that GitHub repo instead.
# Otherwise they're kept in the local lists folder.

def github_settings():
    token, repo = get_secret("GITHUB_TOKEN"), get_secret("GITHUB_REPO")
    if token and repo:
        return token, repo, get_secret("GITHUB_BRANCH"), get_secret("GITHUB_FOLDER", "lists").strip("/")
    return None


def github_request(method, path, body=None):
    # Calls GitHub's contents API for a file or folder in the lists folder; returns the parsed reply
    token, repo, branch, folder = github_settings()
    url = f"https://api.github.com/repos/{repo}/contents/{urllib.parse.quote(folder + '/' + path if path else folder)}"
    if branch and method == "GET":
        url += "?ref=" + urllib.parse.quote(branch)
    if branch and body is not None:
        body["branch"] = branch
    request = urllib.request.Request(
        url, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                 "User-Agent": "SpellingPractice/1.0"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)


def github_file(name):
    # Returns (text, sha) for a saved list, or (None, None) if there's no such list
    try:
        reply = github_request("GET", name + ".txt")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, None
        raise
    return base64.b64decode(reply["content"]).decode("utf-8"), reply["sha"]


def list_names():
    if github_settings():
        try:
            items = github_request("GET", "")
        except urllib.error.HTTPError as e:
            if e.code == 404:  # the folder doesn't exist until the first list is saved
                return []
            raise
        names = [item["name"] for item in items if item.get("type") == "file"]
    else:
        names = os.listdir(LISTS_DIR)
    return sorted(n[:-4] for n in names if n.endswith(".txt"))


def read_list_text(name):
    if github_settings():
        return github_file(name)[0] or ""
    with open(os.path.join(LISTS_DIR, name + ".txt"), encoding="utf-8") as f:
        return f.read()


def write_list_text(name, text):
    if github_settings():
        body = {"message": f"Save {name}", "content": base64.b64encode(text.encode("utf-8")).decode()}
        sha = github_file(name)[1]
        if sha:  # GitHub needs the current version's id to replace an existing file
            body["sha"] = sha
        github_request("PUT", name + ".txt", body)
    else:
        with open(os.path.join(LISTS_DIR, name + ".txt"), "w", encoding="utf-8") as f:
            f.write(text)


def delete_list_file(name):
    if github_settings():
        sha = github_file(name)[1]
        if sha:
            github_request("DELETE", name + ".txt", {"message": f"Delete {name}", "sha": sha})
    else:
        os.remove(os.path.join(LISTS_DIR, name + ".txt"))


def github_api_status(url):
    # Asks GitHub for a page with the token; returns (HTTP status, parsed reply or None)
    token = github_settings()[0]
    request = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
        "User-Agent": "SpellingPractice/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as e:
        return e.code, None


def github_diagnosis(repo):
    # Works out why GitHub refused, so the message can say what to fix
    try:
        user_status, user = github_api_status("https://api.github.com/user")
        if user_status == 401:
            return ("GitHub doesn't accept the token. It may be mistyped, expired, or deleted. "
                    "Make a new one and paste it into GITHUB_TOKEN.")
        owner = f" (the token belongs to {user['login']})" if user else ""
        repo_status, info = github_api_status(f"https://api.github.com/repos/{repo}")
        if repo_status == 404:
            return (f"The token can't see the repo \"{repo}\"{owner}. Either the repo doesn't exist, "
                    "or the token's Repository access doesn't include it. Edit the token on GitHub "
                    "and pick that repo under \"Only select repositories\".")
        if repo_status == 200 and info.get("size") == 0:
            return (f"The repo \"{repo}\" is empty. On GitHub, open it and add a README "
                    "(\"Add a README\" button), then try again.")
        if repo_status == 200:
            return (f"The token can see \"{repo}\"{owner} but can't write to it. Edit the token on GitHub "
                    "and set Repository permissions → Contents to \"Read and write\".")
    except Exception:
        pass
    return None


def storage_error_message(action, error):
    settings = github_settings()
    if settings and isinstance(error, urllib.error.HTTPError) and error.code in (401, 403, 404):
        # GitHub answers 404 for a repo that doesn't exist and for one the token isn't allowed to see
        _, repo, branch, _ = settings
        diagnosis = github_diagnosis(repo) or (
            "Check that GITHUB_REPO is spelled exactly like the repo (owner/name), and that the token "
            "has access to that repo with Contents set to Read and write.")
        return (f"Couldn't {action}: GitHub said {error.code} for the repo \"{repo}\""
                + (f" (branch \"{branch}\")" if branch else "") + ". " + diagnosis)
    return f"Couldn't {action}: {error}. Check the GitHub settings in the app's secrets."


def storage_error(action, error):
    st.error(storage_error_message(action, error))


def load_list(name):
    # Spelling words come first, then the [Vocabulary] line, then "word<tab>definition" lines. Older
    # lists may start with a [Spelling] line and have typed sentences after the spelling words; those
    # sentences are skipped.
    spelling_words, vocab_words, definitions = [], [], {}
    in_vocab = has_spelling_header = False
    for line in read_list_text(name).splitlines():
        if line.strip() == SPELLING_HEADER:
            has_spelling_header = True
            continue
        if line.strip() == VOCAB_HEADER:
            in_vocab = True
            continue
        word, _, extra = line.strip().partition("\t")
        word, extra = word.strip(), extra.strip()
        if not word:
            continue
        if not in_vocab and has_spelling_header:
            spelling_words.append(word)
        # Older lists kept definitions next to spelling words; treat those as vocabulary words
        elif in_vocab or extra:
            vocab_words.append(word)
            if extra:
                definitions[word] = extra
        else:
            spelling_words.append(word)
    return spelling_words, vocab_words, definitions


def save_list(name, spelling_words, vocab_words, definitions):
    lines = list(spelling_words)
    if vocab_words:
        lines.append(VOCAB_HEADER)
        lines += [f"{word}\t{definitions.get(word, '')}" for word in vocab_words]
    write_list_text(name, "".join(line + "\n" for line in lines))


state = st.session_state
state.setdefault("screen", "home")
state.setdefault("spelling_words", [])
state.setdefault("vocab_words", [])
state.setdefault("definitions", {})
state.setdefault("sentences", {})
state.setdefault("word_count", 0)
state.setdefault("mode", "spelling")
state.setdefault("test_words", [])
state.setdefault("current", 0)
state.setdefault("correct_count", 0)
state.setdefault("mistakes", [])
state.setdefault("misspelled", [])
state.setdefault("list_name", "")
state.setdefault("notice", None)
state.setdefault("speak_id", 0)
state.setdefault("test_id", 0)


def go(screen):
    state.screen = screen
    st.rerun()


def forget_table_edits():
    # The list editor is rebuilt from spelling_words/vocab_words the next time it's shown
    state.editor_ready = False


def new_row(word="", definition=""):
    # Each row gets an id that's never reused, so its text boxes keep their own values
    state.next_id = state.get("next_id", 0) + 1
    state[f"w{state.next_id}"] = word
    state[f"d{state.next_id}"] = definition
    return state.next_id


def setup_editor():
    state.spelling_ids = [new_row(w) for w in state.spelling_words]
    state.vocab_ids = [new_row(w, state.definitions.get(w, "")) for w in state.vocab_words]
    state.list_name_input = state.list_name
    state.editor_ready = True


# Button callbacks for the list editor; they run before the page redraws
def move_row(row_id, to_vocab):
    source, target = (state.spelling_ids, state.vocab_ids) if to_vocab else (state.vocab_ids, state.spelling_ids)
    source.remove(row_id)
    target.append(row_id)


def delete_row(row_id):
    for ids in (state.spelling_ids, state.vocab_ids):
        if row_id in ids:
            ids.remove(row_id)


def add_row(to_vocab):
    (state.vocab_ids if to_vocab else state.spelling_ids).append(new_row())


def look_up_missing():
    found, not_found = 0, []
    for i in state.vocab_ids:
        word = " ".join(state.get(f"w{i}", "").split())
        if word and not state.get(f"d{i}", "").strip():
            definition = look_up_definition(word)
            if definition:
                state[f"d{i}"] = definition
                found += 1
            else:
                not_found.append(word)
    state.notice = f"Filled in {found} definitions. Check them against your book before saving."
    if not_found:
        state.notice += " No definition found for: " + ", ".join(not_found) + "."


def add_sound_alikes():
    # Adds two words that sound alike as spelling words; a word already in the list keeps its place.
    # Claude's sentences show which one is meant, since it sees both words in the list.
    words = [" ".join(state.get(k, "").split()) for k in ("alike_1", "alike_2")]
    if not all(words):
        state.notice = "Type both sound-alike words first."
        return
    if words[0].lower() == words[1].lower():
        state.notice = "The two sound-alike words need to be spelled differently."
        return
    problems = [f"{w}: {p}" for w in words if (p := check_entry(w))]
    if problems:
        state.notice = " ".join(problems)
        return
    in_list = {" ".join(state.get(f"w{i}", "").split()).lower() for i in state.spelling_ids}
    for word in words:
        if word.lower() not in in_list:
            state.spelling_ids.append(new_row(word))
    state.notice = f"Added {words[0]} and {words[1]}."
    state.alike_1 = state.alike_2 = ""


def editor_pairs(ids):
    # The (word, definition) pairs currently typed into the editor, skipping blank rows
    pairs = [(" ".join(state.get(f"w{i}", "").split()), " ".join(state.get(f"d{i}", "").split())) for i in ids]
    return [(w, d) for w, d in pairs if w]


def hide_word(text, word, inside_words=False):
    # Blanks out the word, ignoring case, along with disguised copies that would give the spelling away:
    # letters split up by spaces or punctuation ("a m b-u.l a n c e") and the word written backwards.
    # Disguised copies are only hidden when they stand on their own (not inside longer words); with
    # inside_words, the word written normally is hidden inside longer words too ("run" in "running").
    if inside_words:
        text = re.sub(re.escape(word), "_____", text, flags=re.IGNORECASE)
    letters = [c for c in word if c.isalnum()]
    if not letters:
        return text
    between = r"[\W_]*"  # anything that isn't a letter or digit
    pattern = "|".join(between.join(re.escape(c) for c in spelling)
                       for spelling in {"".join(letters), "".join(reversed(letters))})
    return re.sub(r"(?<![^\W_])(?:" + pattern + r")(?![^\W_])", "_____", text, flags=re.IGNORECASE)


# Shared browser-side speech code: the voice list only exists in the browser, so the chosen voice is
# remembered in the browser's localStorage rather than in Streamlit
VOICE_JS = """
const synth = (window.parent || window).speechSynthesis;
const VOICE_KEY = "spellingVoice";
function savedVoiceName() {
    try { return (window.parent || window).localStorage.getItem(VOICE_KEY) || ""; } catch (e) { return ""; }
}
function saveVoiceName(name) {
    try { (window.parent || window).localStorage.setItem(VOICE_KEY, name); } catch (e) {}
}
function englishVoices() {
    // Prefer the clearer neural voices (Edge "Natural"/"Online", Chrome "Google") over the old robotic ones.
    // "Multilingual" voices guess the language from the text, so single words like "prudent" come out French.
    const rank = v => (/multilingual/i.test(v.name) ? 10 : 0)
                    + (/natural/i.test(v.name) ? 0 : /online|google/i.test(v.name) ? 1 : 2)
                    + (v.lang === "en-US" ? 0 : 0.5);
    return synth.getVoices().filter(v => v.lang.startsWith("en")).sort((a, b) => rank(a) - rank(b));
}
function pickVoice() {
    const voices = englishVoices();
    return voices.find(v => v.name === savedVoiceName()) || voices[0];
}
function speak(text) {
    synth.cancel();
    const u = new SpeechSynthesisUtterance(text);
    const voice = pickVoice();
    if (voice) { u.voice = voice; u.lang = voice.lang; }
    u.rate = 0.8;  // a bit slower so each sound is distinct
    synth.speak(u);
}
function whenVoicesReady(fn) {
    // The voice list loads in the background the first time, so wait for it if it's still empty
    if (synth.getVoices().length) fn();
    else synth.addEventListener("voiceschanged", fn, {once: true});
}
"""


def say(text):
    # speak_id changes every time so the snippet re-runs even for the same word
    state.speak_id += 1
    components.html(
        f"""<script>{VOICE_JS}
        whenVoicesReady(() => speak({json.dumps(text)}));
        </script><!-- {state.speak_id} -->""",
        height=0,
    )


# The test lock: it runs in the app page itself (not in a throwaway component frame), so it keeps
# working across Streamlit's reruns. During a test it switches off every kind of spelling help on
# the answer box, blocks right-click, copy, paste and drag, keeps the test in full screen (on
# Chromium browsers it also captures Alt+Tab and the Windows key there), warns before the tab or
# app is closed, and notes every time the student leaves full screen or switches away. A web page
# can't stop someone from leaving, so that's shown on the results instead.
LOCK_JS = r"""
(function () {
    if (window.__testLock) return;
    const doc = document;
    // On Streamlit Community Cloud the app runs inside a frame, so full screen and keyboard lock
    // go to the highest window this page is allowed to reach
    let topWin = window;
    try { while (topWin.parent !== topWin && topWin.parent.document) topWin = topWin.parent; } catch (e) {}
    const topDoc = topWin.document;
    const canFullscreen = !!(topDoc.fullscreenEnabled && topDoc.documentElement.requestFullscreen);
    const lock = window.__testLock = {active: false, testId: null, events: []};

    // Spellcheck, autocorrect, Edge/Chrome writing suggestions, autofill, Grammarly, Microsoft
    // Editor and LanguageTool each listen to a different attribute
    const QUIET = {spellcheck: "false", autocorrect: "off", autocapitalize: "off", autocomplete: "off",
        writingsuggestions: "false", "data-gramm": "false", "data-gramm_editor": "false",
        "data-enable-grammarly": "false", "data-ms-editor": "false", "data-lt-active": "false"};
    function quiet() {
        if (!lock.active) return;
        doc.querySelectorAll("input[type=text], input:not([type]), textarea").forEach(el => {
            for (const [name, value] of Object.entries(QUIET))
                if (el.getAttribute(name) !== value) el.setAttribute(name, value);
        });
    }
    new MutationObserver(quiet).observe(doc.body, {childList: true, subtree: true, attributes: true,
        attributeFilter: Object.keys(QUIET)});
    // Also check four times a second all through the test, and switch spellcheck or spelling
    // suggestions back off if anything turned them on (an endless loop would freeze the page)
    setInterval(quiet, 250);

    const overlay = doc.createElement("div");
    overlay.style.cssText = "position:fixed;inset:0;z-index:2147483647;display:none;flex-direction:column;" +
        "align-items:center;justify-content:center;gap:14px;padding:2rem;text-align:center;cursor:pointer;" +
        "background:rgba(14,17,23,.96);color:#fff;font:20px 'Source Sans Pro',sans-serif";
    const title = doc.createElement("div");
    title.style.cssText = "font-size:30px;font-weight:600";
    title.textContent = "Spelling test";
    const message = doc.createElement("div");
    const hint = doc.createElement("div");
    hint.style.opacity = ".8";
    overlay.append(title, message, hint);
    doc.body.appendChild(overlay);

    function showOverlay(text) {
        if (!lock.active) return;
        message.textContent = text;
        hint.textContent = canFullscreen ? "Click anywhere to go back to the test in full screen."
                                         : "Click anywhere to go back to the test.";
        overlay.style.display = "flex";
    }
    function focusAnswer() {
        const box = doc.querySelector('input[aria-label="Your answer"]');
        if (box) box.focus();
    }
    function lockKeys() {
        // Captures Escape (it must be held to leave full screen), Alt+Tab and the Windows key
        const kb = topWin.navigator.keyboard;
        if (kb && kb.lock) kb.lock().catch(() => {});
    }
    function goBack() {
        if (canFullscreen && !topDoc.fullscreenElement) {
            topDoc.documentElement.requestFullscreen({navigationUI: "hide"}).then(lockKeys).catch(() => {});
        } else {
            overlay.style.display = "none";
            lockKeys();
            focusAnswer();
        }
    }
    overlay.addEventListener("click", goBack);

    function note(what) { if (lock.active) lock.events.push(what); }

    topDoc.addEventListener("fullscreenchange", () => {
        if (!lock.active) return;
        if (topDoc.fullscreenElement) {
            overlay.style.display = "none";
            focusAnswer();
        } else {
            note("Left full screen");
            showOverlay("You left full screen. That will show on your results.");
        }
    });

    // Switching windows or tabs: focus moving into one of the app's own frames doesn't count
    let away = false;
    function checkAway() {
        setTimeout(() => {
            if (!lock.active) return;
            const gone = topDoc.hidden || !topDoc.hasFocus();
            if (gone && !away) {
                away = true;
                note("Switched to another window or tab");
                showOverlay("You switched away from the test. That will show on your results.");
            } else if (!gone) {
                away = false;
            }
        }, 150);
    }
    topWin.addEventListener("blur", checkAway);
    topWin.addEventListener("focus", checkAway);
    topDoc.addEventListener("visibilitychange", checkAway);

    const stop = e => { if (lock.active) { e.preventDefault(); e.stopPropagation(); } };
    for (const type of ["contextmenu", "copy", "cut", "paste", "drop", "dragstart"])
        doc.addEventListener(type, stop, true);
    // Paste, drop and accepting a spelling suggestion all arrive as these kinds of input
    const BLOCKED_INPUT = ["insertFromPaste", "insertFromPasteAsQuotation", "insertFromDrop",
                           "insertFromYank", "insertReplacementText"];
    doc.addEventListener("beforeinput", e => { if (BLOCKED_INPUT.includes(e.inputType)) stop(e); }, true);
    doc.addEventListener("keydown", e => {
        if (!lock.active) return;
        // Browsers never let a page stop someone leaving full screen, but the very next key they
        // press puts the test back in full screen instead of typing anything
        if (canFullscreen && !topDoc.fullscreenElement && e.key !== "Escape") { stop(e); goBack(); return; }
        const key = e.key.toLowerCase();
        const mod = e.ctrlKey || e.metaKey;
        if (key === "f12" || key === "contextmenu" ||
            (key === "tab" && e.target.tagName === "INPUT") ||  // Tab accepts inline word suggestions
            (mod && "cvxfgpsuhjo".includes(key) && key.length === 1) ||
            (mod && e.shiftKey && "icj".includes(key) && key.length === 1)) stop(e);
    }, true);

    const warn = e => { if (lock.active) { e.preventDefault(); e.returnValue = ""; } };
    topWin.addEventListener("beforeunload", warn);
    if (topWin !== window) window.addEventListener("beforeunload", warn);

    lock.start = testId => {
        if (testId !== lock.testId) { lock.testId = testId; lock.events = []; away = false; }
        lock.active = true;
        quiet();
        if (canFullscreen && !topDoc.fullscreenElement)
            showOverlay("The test runs in full screen. Copying, pasting, right-clicking and spelling " +
                        "suggestions are switched off, and leaving the test will show on your results.");
    };
    lock.stop = () => {
        lock.active = false;
        overlay.style.display = "none";
        const kb = topWin.navigator.keyboard;
        if (kb && kb.unlock) kb.unlock();
        if (topDoc.fullscreenElement) topDoc.exitFullscreen().catch(() => {});
    };
})();
"""


def test_lock(active):
    # Installs the lock into the app page once, then switches it on for this test or off again
    call = f"start({state.test_id})" if active else "stop()"
    components.html(
        f"""<script>
        const page = window.parent;
        if (!page.__testLock) {{
            const s = page.document.createElement("script");
            s.textContent = {json.dumps(LOCK_JS)};
            page.document.head.appendChild(s);
        }}
        page.__testLock.{call};
        </script>""",
        height=0,
    )


def lock_report():
    # Ends the lock and shows on the results whether the student left the test
    test_lock(False)
    components.html(
        """
        <style>
            body { margin: 0; font-family: "Source Sans Pro", sans-serif; font-size: 16px; }
            div { padding: 12px 16px; border-radius: 8px; }
            .ok { background: rgba(33, 195, 84, .12); color: #177233; }
            .bad { background: rgba(255, 43, 43, .1); color: #7d353b; }
            @media (prefers-color-scheme: dark) { .ok { color: #3dd56d; } .bad { color: #ff6c6c; } }
        </style>
        <div id="report"></div>
        <script>
        const lock = window.parent.__testLock;
        const events = lock ? lock.events : [];
        const box = document.getElementById("report");
        if (!events.length) {
            box.className = "ok";
            box.textContent = "Stayed in the test the whole time.";
        } else {
            const counts = {};
            for (const e of events) counts[e] = (counts[e] || 0) + 1;
            box.className = "bad";
            box.textContent = "Left the test during the test: " + Object.entries(counts)
                .map(([what, n]) => what + " (" + n + (n === 1 ? " time)" : " times)")).join(", ");
        }
        </script>""",
        height=70,
    )


def voice_picker():
    components.html(
        f"""
        <style>
            body {{ margin: 0; font-family: "Source Sans Pro", sans-serif; font-size: 14px; color: #31333f; }}
            @media (prefers-color-scheme: dark) {{ body {{ color: #fafafa; }} }}
            label {{ display: block; margin-bottom: 4px; }}
            select {{ width: 100%; padding: 6px; font-size: 14px; border-radius: 6px; margin-bottom: 8px; }}
            button {{ padding: 6px 12px; font-size: 14px; border-radius: 6px; cursor: pointer; }}
        </style>
        <label for="voice">Voice</label>
        <select id="voice"></select>
        <button id="test">Test voice</button>
        <script>{VOICE_JS}
        const menu = document.getElementById("voice");
        function fill() {{
            const current = pickVoice();
            menu.innerHTML = "";
            for (const v of englishVoices()) {{
                const opt = new Option(v.name + " (" + v.lang + ")", v.name);
                opt.selected = current && v.name === current.name;
                menu.add(opt);
            }}
            if (!menu.options.length) menu.add(new Option("No English voices found", ""));
        }}
        whenVoicesReady(fill);
        menu.addEventListener("change", () => {{ saveVoiceName(menu.value); speak("prudent"); }});
        document.getElementById("test").addEventListener("click", () => speak("prudent"));
        </script>""",
        height=110,
    )


def start_practice(mode=None):
    state.mode = mode or state.mode
    if state.mode == "definition":
        # Only vocabulary words with a definition are in the definition test
        state.test_words = [w for w in state.vocab_words if state.definitions.get(w)]
        random.shuffle(state.test_words)
    else:
        # The spelling test only covers spelling words; vocabulary words are never spelling-tested
        name = state.list_name or state.get("list_name_input", "")
        state.test_words = list(state.spelling_words)
        if not state.test_words:
            state.notice = f"{name} has no spelling words to test yet."
            go("view")
            return
        # Example sentences tell apart words that sound alike, like weather and whether
        state.notice = None
        state.sentences = example_sentences(state.test_words)
        if state.notice:
            state.notice += " Built-in sentences are shown for common sound-alike words only."
        # Shuffled only after the sentences are fetched: they're kept by the list's own order, so a
        # new order each test doesn't mean asking Claude again
        random.shuffle(state.test_words)
    state.test_id += 1  # a new test starts a fresh record of leaving the test
    state.current = 0
    state.correct_count = 0
    state.mistakes = []
    state.misspelled = []
    go("practice")


def show_notice():
    # Messages that need to survive a rerun, shown once
    if state.notice:
        st.info(state.notice)
        state.notice = None


with st.sidebar:
    voice_picker()

st.title("Spelling Practice")
st.caption("Listen to each word and type how it's spelled, or read a definition and type the word.")

if state.screen == "home":
    show_notice()
    st.subheader("Saved lists")
    try:
        saved_lists = list_names()
    except Exception as e:
        storage_error("load the saved lists", e)
        saved_lists = []
    if not saved_lists:
        st.write("No saved lists yet.")
    for name in saved_lists:
        st.markdown(f"**{name}**")
        if state.get("confirm_delete") == name:
            # Deleting can't be undone, so ask first
            st.warning(f"Delete {name} for good? This can't be undone.")
            yes_col, no_col = st.columns(2)
            if yes_col.button("Yes, delete it", key="yes_del_" + name, type="primary", use_container_width=True):
                try:
                    delete_list_file(name)
                    state.confirm_delete = None
                    state.notice = f"Deleted {name}."
                    st.rerun()
                except Exception as e:
                    storage_error(f"delete {name}", e)
            if no_col.button("Cancel", key="no_del_" + name, use_container_width=True):
                state.confirm_delete = None
                st.rerun()
            continue
        spelling_col, definition_col, view_col, delete_col = st.columns(4)
        spelling = spelling_col.button("Spelling test", key="spell_" + name, use_container_width=True)
        definition = definition_col.button("Definition test", key="def_" + name, use_container_width=True)
        view = view_col.button("View list", key="view_" + name, use_container_width=True)
        if delete_col.button("Delete list", key="del_" + name, use_container_width=True):
            state.confirm_delete = name
            st.rerun()
        if spelling or definition or view:
            try:
                state.spelling_words, state.vocab_words, state.definitions = load_list(name)
            except Exception as e:
                storage_error(f"open {name}", e)
                continue
            state.list_name = name
            if spelling:
                start_practice("spelling")
            if definition:
                if any(state.definitions.get(w) for w in state.vocab_words):
                    start_practice("definition")
                state.notice = (f"{name} has no vocabulary words with definitions yet. "
                                "Add them in the Vocabulary words table, then save.")
            forget_table_edits()
            go("view")
    if st.button("Make a new list", type="primary"):
        go("count")

elif state.screen == "count":
    st.subheader("New list")
    with st.form("count_form"):
        count = st.number_input("How many words? (spelling and vocabulary together)", min_value=1, step=1)
        if st.form_submit_button("Next", type="primary"):
            state.word_count = int(count)
            state.spelling_words = []
            state.vocab_words = []
            state.definitions = {}
            state.list_name = ""
            forget_table_edits()
            go("enter")
    if st.button("Cancel"):
        go("home")

elif state.screen == "enter":
    entered = len(state.spelling_words) + len(state.vocab_words)
    # The total can be changed while entering words, but not below the words already entered
    state.word_count = int(st.number_input(
        "Total words in list", min_value=max(1, entered), value=state.word_count, step=1))
    if entered >= state.word_count:
        go("review")
    st.subheader(f"Enter word {entered + 1} of {state.word_count}")
    with st.form("word_form", clear_on_submit=True):
        word = " ".join(st.text_input("Word").split())
        is_vocab = st.checkbox("This is a vocabulary word")
        definition = st.text_input("Definition (vocabulary words only)").strip()
        if st.form_submit_button("Add word", type="primary"):
            # Only accept dictionary words, so typos don't end up in the list
            problem = check_entry(word)
            if problem:
                st.error(problem)
            elif definition and not is_vocab:
                st.error("Only vocabulary words have definitions. Check \"This is a vocabulary word\" "
                         "or clear the definition.")
            else:
                if is_vocab:
                    state.vocab_words.append(word)
                    if definition:
                        state.definitions[word] = definition
                else:
                    state.spelling_words.append(word)
                go("enter" if entered + 1 < state.word_count else "review")
    if state.spelling_words:
        st.write("Spelling words so far: " + ", ".join(state.spelling_words))
    if state.vocab_words:
        st.write("Vocabulary words so far: " + ", ".join(state.vocab_words))
    if entered:
        if st.button("Finish list now"):
            go("review")
    if st.button("Cancel"):
        go("home")

elif state.screen in ("review", "view"):
    # "review" is the last step of making a new list; "view" opens a saved list from the home screen
    viewing = state.screen == "view"
    if not state.get("editor_ready"):
        setup_editor()
    st.subheader(state.list_name if viewing else "Check your list")
    show_notice()

    st.markdown("**Spelling words** (spelling test only)")
    st.caption("When a spelling test starts, Claude writes an example sentence for each word to tell "
               "apart words that sound alike, like weather and whether. It's shown with the word blanked out.")
    for i in state.spelling_ids:
        word_col, move_col, delete_col = st.columns([8, 2, 1], vertical_alignment="center")
        word_col.text_input("Word", key=f"w{i}", label_visibility="collapsed", placeholder="Word")
        move_col.button("Move to vocab", key=f"move{i}", on_click=move_row, args=(i, True),
                        use_container_width=True)
        delete_col.button("✕", key=f"delete{i}", on_click=delete_row, args=(i,), help="Delete this word")
    add_spelling_col, rewrite_col = st.columns(2)
    add_spelling_col.button("+ Add spelling word", on_click=add_row, args=(False,))
    if viewing and rewrite_col.button(
            "Write new sentences", help="Claude writes new example sentences for these spelling words, "
                                        "starting fresh. They're used from the next spelling test on."):
        words = [w for w, _ in editor_pairs(state.spelling_ids)]
        if not words:
            state.notice = "Add some spelling words first."
        else:
            state.notice = None
            example_sentences(words, rewrite=True)
            if state.notice:
                state.notice += " The next spelling test will try again."
            else:
                # Count only the sentences that will really be shown
                written = claude_sentences(tuple(words), sentence_versions()[tuple(words)])
                missing = [w for w in words if w not in written]
                state.notice = (f"Claude wrote new example sentences for {len(written)} of {len(words)} "
                                "spelling words. They're used from the next spelling test on.")
                if missing:
                    state.notice += " No usable sentence for: " + ", ".join(missing) + "."
        st.rerun()

    st.markdown("**Add sound-alike words**")
    st.caption("Type two words that sound the same, like weather and whether. Both are added as "
               "spelling words, and Claude's sentences will show which one is meant.")
    first_col, second_col, alike_col = st.columns([3, 3, 2], vertical_alignment="bottom")
    first_col.text_input("First word", key="alike_1", placeholder="weather")
    second_col.text_input("Second word", key="alike_2", placeholder="whether")
    alike_col.button("Add both", on_click=add_sound_alikes, use_container_width=True)

    st.markdown("**Vocabulary words** (definition test only)")
    for i in state.vocab_ids:
        word_col, definition_col, move_col, delete_col = st.columns([3, 5, 2, 1], vertical_alignment="center")
        word_col.text_input("Word", key=f"w{i}", label_visibility="collapsed", placeholder="Word")
        definition_col.text_input("Definition", key=f"d{i}", label_visibility="collapsed", placeholder="Definition")
        move_col.button("Move to spelling", key=f"move{i}", on_click=move_row, args=(i, False),
                        use_container_width=True)
        delete_col.button("✕", key=f"delete{i}", on_click=delete_row, args=(i,), help="Delete this word")
    add_col, look_up_col = st.columns(2)
    add_col.button("+ Add vocabulary word", on_click=add_row, args=(True,))
    with look_up_col:
        st.button("Look up missing definitions", on_click=look_up_missing)

    st.divider()
    name = st.text_input("List name", key="list_name_input", placeholder="words").strip() or "words"
    if viewing:
        save_col, back_col = st.columns(2)
        save = save_col.button("Save changes", type="primary", use_container_width=True)
        skip = False
        back = back_col.button("Back to lists", use_container_width=True)
    else:
        save_col, skip_col = st.columns(2)
        save = save_col.button("Save and practice", type="primary", use_container_width=True)
        skip = skip_col.button("Practice without saving", use_container_width=True)
        back = False
    if back:
        go("home")

    spelling_pairs = editor_pairs(state.spelling_ids)
    vocab_pairs = editor_pairs(state.vocab_ids)
    if save or skip:
        # Re-check every word, since edits could have added typos
        problems = [f"{w}: {p}" for w, _ in spelling_pairs + vocab_pairs if (p := check_entry(w))]
        if not spelling_pairs and not vocab_pairs:
            st.error("The list needs at least one word.")
        elif problems:
            for p in problems:
                st.error(p)
        elif save and not re.fullmatch(r"[\w\- ]+", name):
            # Only allow simple names so a list name can't point outside the lists folder
            st.error("List names can only use letters, numbers, spaces, - and _.")
        else:
            state.spelling_words = [w for w, _ in spelling_pairs]
            state.vocab_words = [w for w, _ in vocab_pairs]
            state.definitions = {w: d for w, d in vocab_pairs if d}
            saved = True
            if save:
                try:
                    save_list(name, state.spelling_words, state.vocab_words, state.definitions)
                except Exception as e:
                    storage_error(f"save {name}", e)
                    saved = False
            if saved and viewing:
                st.success(f"Saved {len(state.spelling_words)} spelling words and "
                           f"{len(state.vocab_words)} vocabulary words to {name}.")
            elif saved:
                start_practice("spelling")

elif state.screen == "practice":
    word = state.test_words[state.current]
    st.subheader(f"Word {state.current + 1} of {len(state.test_words)}")
    show_notice()

    if state.mode == "definition":
        # Hide the word itself if the definition happens to use it
        clue = hide_word(state.definitions[word], word, inside_words=True)
        st.write("Type the word that matches this definition:")
        st.info(clue)
    else:
        # A sentence tells apart words that sound alike, like weather and whether
        sentence = state.sentences.get(word)
        if sentence:
            st.info(hide_word(sentence, word))
        st.write("Press Enter with no answer to hear the word again.")
    with st.form("answer_form", clear_on_submit=True):
        answer = st.text_input("Your answer", autocomplete="off")
        submitted = st.form_submit_button("Check", type="primary")
    test_lock(True)
    if state.mode == "spelling" and (st.button("Hear again") or not submitted or answer == ""):
        say(word)
    elif submitted and answer != "":
        # Record the answer and move straight on; results are only shown at the end
        if answer == word:
            state.correct_count += 1
        elif state.mode == "definition" and close_enough(answer, word):
            # The definition test checks that you know the word, so a misspelling still counts
            state.correct_count += 1
            state.misspelled.append({"Your answer": answer, "Correct spelling": word})
        elif state.mode == "definition":
            state.mistakes.append({"Definition": state.definitions[word], "Your answer": answer, "Correct word": word})
        else:
            state.mistakes.append({"Your spelling": answer, "Correct spelling": word})
        state.current += 1
        go("practice" if state.current < len(state.test_words) else "results")

elif state.screen == "results":
    st.subheader("Test completed")
    st.metric("Score", f"{state.correct_count} out of {len(state.test_words)} correct")
    lock_report()
    if state.mistakes:
        st.write("Words to work on:")
        st.dataframe(state.mistakes, hide_index=True)
    else:
        st.success("You got every word correct!")
    if state.misspelled:
        st.write("Right word, but check the spelling (these still counted as correct):")
        st.dataframe(state.misspelled, hide_index=True)
    if st.button("Practice again", type="primary"):
        start_practice()
    if st.button("Back to lists"):
        go("home")
