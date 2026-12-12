# -*- coding: utf-8 -*-
"""주식노트: the daily PDF note built from a finished, locked change-report run.

Flow: run results -> note.json (numbers only through card tokens) -> decision
lock check -> HTML -> PDF -> Telegram document + Notion page, each channel
delivered once per report id.
"""
