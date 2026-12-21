"""Trusted in-tree extensions. File plugins only receive a scoped document session."""

from .pdf_page import Page

FILE_PLUGINS = (Page,)
