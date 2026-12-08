SHELL := /bin/sh

.DEFAULT_GOAL=_help

.PHONY: _help
_help:
	@printf '%s\n' 'Targets: format lint pdf (set f=... )'

define require_f
	@if [ -z "$(f)" ]; then echo "error: set f=FILE" >&2; exit 2; fi; \
	if [ -z "$(FILES)" ]; then echo "error: file not found or invalid: $(f)" >&2; exit 2; fi
endef

FILES := $(filter-out %.pdf,$(wildcard $(f)))
FILES_Q := $(foreach file,$(FILES),"$(file)")
MD_FILES := $(filter %.md,$(FILES))
MD_FILES_Q := $(foreach file,$(MD_FILES),"$(file)")

define require_md
	@if [ -z "$(f)" ]; then echo "error: set f=FILE" >&2; exit 2; fi; \
	if [ -z "$(MD_FILES)" ]; then echo "error: no Markdown files matched: $(f)" >&2; exit 2; fi
endef

PRETTIER_WIDTH ?= 120

.PHONY: format
format:
	$(require_f)
	prettier --prose-wrap always --print-width $(PRETTIER_WIDTH) --write -- $(FILES_Q)

.PHONY: lint
lint:
	$(require_md)
	PRETTIER_WIDTH=$(PRETTIER_WIDTH) markdownlint --config .markdownlint.js -- $(MD_FILES_Q)

.PHONY: python
python:
	isort --profile black $$(git ls-files '*.py')
	black $$(git ls-files '*.py')
	ruff format $$(git ls-files '*.py')
	ruff check --fix $$(git ls-files '*.py')
	mypy $$(git ls-files '*.py')
	# pylint $$(git ls-files '*.py')


GIT_COMMIT ?= $(shell git rev-parse --short=12 HEAD 2>/dev/null || echo "unknown")
SOURCE_DATE_EPOCH ?= $(shell git show -s --format=%ct HEAD 2>/dev/null || date +%s)
DATE ?= $(shell perl -MPOSIX=strftime -e 'print strftime("%F", gmtime(shift))' $(SOURCE_DATE_EPOCH))
QPDF ?= qpdf
GPG ?= gpg
QDF_NORMALIZER ?= ../tools/normalize_pdf_qdf.pl

.PHONY: pdf
pdf:
	$(require_f)
	set -e; \
	title="$$(awk '/^# / { sub(/^# /, ""); print; exit } /^=+[[:space:]]*$$/ { print previous; exit } /^[[:space:]]*$$/ { next } { previous = $$0 }' "$(f)")"; \
	raw_pdf="$(f).tmp.raw.pdf"; \
	qdf_pdf="$(f).tmp.qdf.pdf"; \
	norm_pdf="$(f).tmp.norm.qdf.pdf"; \
	final_tmp="$(f).tmp.final.pdf"; \
	trap 'rm -f "$$raw_pdf" "$$qdf_pdf" "$$norm_pdf" "$$final_tmp"' EXIT; \
	SOURCE_DATE_EPOCH="$(SOURCE_DATE_EPOCH)" FORCE_SOURCE_DATE=1 \
	pandoc "$(f)" -o "$$raw_pdf" \
	  --pdf-engine=xelatex \
	  --lua-filter=pdf-headings.lua \
	  --include-in-header=pdf-header.tex \
	  --number-sections \
	  -V geometry:margin=0.65in \
	  -V colorlinks=true \
	  -V urlcolor=blue \
	  -V linkcolor=blue \
	  -V pagestyle=empty \
	  -M title="$$title" \
	  -M subject="Compiled by Shane [$(DATE)]" \
	  -M keywords="commit $(GIT_COMMIT)"; \
	"$(QPDF)" --qdf --object-streams=disable "$$raw_pdf" "$$qdf_pdf"; \
	perl "$(QDF_NORMALIZER)" "$$qdf_pdf" "$$norm_pdf"; \
	"$(QPDF)" --deterministic-id --linearize "$$norm_pdf" "$$final_tmp"; \
	mv "$$final_tmp" "$(f).pdf"; \

.PHONY: sign
sign:
	$(require_f)
	"$(GPG)" --batch --yes --armor --detach-sign --output "$(f).pdf.asc" "$(f).pdf"
