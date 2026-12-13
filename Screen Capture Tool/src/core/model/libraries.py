"""Recognise third-party libraries that are bundled into a project (jQuery, AngularJS, TinyMCE and the like).

They are a large part of many web projects and none of it is the client's own code, so reviewing them line by line costs time
and money and adds nothing to a business assessment. A library is recognised from its path, name and header and is recorded
with its name and version; it is listed in the report as identified but not reviewed. Nothing here calls a model."""
import os
import re
from pathlib import Path

LIBRARY_EXTENSIONS = {"js", "css"}
VENDOR_DIRS = {"lib", "libs", "vendor", "vendors", "third_party", "third-party", "thirdparty", "bower_components",
               "jspm_packages", "external", "externals"}
CANONICAL = {
    "jquery": "jQuery", "jquery-ui": "jQuery UI", "jqueryui": "jQuery UI", "angular": "AngularJS", "angularjs": "AngularJS",
    "bootstrap": "Bootstrap", "moment": "Moment.js", "moment-with-locales": "Moment.js", "tinymce": "TinyMCE",
    "knockout": "Knockout", "underscore": "Underscore.js", "lodash": "Lodash", "backbone": "Backbone.js", "d3": "D3",
    "modernizr": "Modernizr", "respond": "Respond.js", "html5shiv": "html5shiv", "summernote": "Summernote",
    "ckeditor": "CKEditor", "select2": "Select2", "datatables": "DataTables", "highcharts": "Highcharts", "popper": "Popper.js",
    "handlebars": "Handlebars", "mustache": "Mustache", "require": "RequireJS", "ember": "Ember.js", "react": "React",
    "react-dom": "React", "vue": "Vue.js", "prism": "Prism", "highlight": "highlight.js", "fontawesome": "Font Awesome",
    "font-awesome": "Font Awesome", "syntaxhighlighter": "SyntaxHighlighter", "shcore": "SyntaxHighlighter",
    "mediaelement": "MediaElement.js", "mediaelement-and-player": "MediaElement.js", "angular-route": "AngularJS",
    "angular-sanitize": "AngularJS", "angular-animate": "AngularJS", "angular-mocks": "AngularJS", "angular-scenario": "AngularJS",
}
_KNOWN = re.compile(r"^(" + "|".join(sorted(map(re.escape, CANONICAL), key=len, reverse=True)) + r")$")
_PREFIX = re.compile(r"^(jquery|angular|bootstrap|tinymce|knockout|moment|summernote|syntaxhighlighter|mediaelement|sh(?:brush|core|legacy))[-_.]")
_BANNER = re.compile(r"@license|@preserve|licen[sc]ed under|\bMIT License\b|Apache License|GNU (?:Lesser |Affero )?General Public|"
                     r"\(c\)\s*(?:19|20)\d\d|copyright\s*(?:\(c\)|©)?\s*(?:19|20)\d\d|released under", re.I)
GENERIC = {"plugin", "editor_plugin", "theme", "skin", "styles", "style", "main", "index", "bundle", "content", "ui"}
_VERSION_IN_NAME = re.compile(r"[-_.]v?(\d+(?:\.\d+){1,3})(?=[-_.]|$)")
_VERSION_IN_HEAD = re.compile(r"\bv?(\d+\.\d+(?:\.\d+){0,2})\b")


def enabled() -> bool:
    return os.environ.get("CODESNAP_SKIP_LIBRARIES", "1").lower() not in ("0", "false", "off", "no")


def _stem(filename: str) -> str:
    stem = re.sub(r"\.(min|packed|bundle)(?=\.|$)", "", filename.lower())
    stem = stem.rsplit(".", 1)[0] if "." in stem else stem
    return re.sub(r"[-_.]v?\d+(?:\.\d+)*(?:[-_.](?:min|beta|rc)\d*)?$", "", stem)


def identify(path: str, text: str):
    """{name, version, why} when the file is a bundled third-party library, else None."""
    rel = Path(path)
    ext = rel.suffix.lower().lstrip(".")
    if ext not in LIBRARY_EXTENSIONS or not text:
        return None
    lines = text.split("\n")
    head = "\n".join(lines[:40])
    banner = bool(_BANNER.search(head))
    minified = ".min." in rel.name.lower() or any(len(x) > 2000 for x in lines[:20])
    big = len(lines) > 3000
    stem = _stem(rel.name)
    known = bool(_KNOWN.match(stem))
    prefixed = bool(_PREFIX.match(stem)) and (banner or minified or len(lines) > 500)
    vendor = any(part.lower() in VENDOR_DIRS for part in rel.parts[:-1])
    if not (minified or known or prefixed or (vendor and (banner or big)) or (big and banner)):
        return None
    why = "minified" if minified else "known library" if (known or prefixed) else "bundled under a vendor folder" if vendor else "licence header"
    stem = re.sub(r"^\d+[-_.]", "", stem)                      # "03-jquery.validate.min.js": the number is only load order
    if stem in GENERIC and len(rel.parts) > 1:                  # plugin.min.js, editor_plugin.js: the folder says what it belongs to
        stem = f"{rel.parts[-2]} {stem}"
    # a plugin such as jquery.validate is its own library: it keeps its own name, and the version found belongs to it
    name = CANONICAL[_KNOWN.match(stem).group(1)] if known else (re.sub(r"[-_.]+", " ", stem).strip() or rel.stem)
    found = _VERSION_IN_NAME.search(rel.name.lower())
    if not found:
        found = _VERSION_IN_HEAD.search(head)
    return {"name": name, "version": found.group(1) if found else None, "why": why}
