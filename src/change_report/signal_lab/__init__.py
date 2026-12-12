# -*- coding: utf-8 -*-
"""멀린 테크놀로지: price-only techniques, tested on history before they are trusted.

Nothing here calls an AI. A technique is registered in ``techniques.json`` with its
hypothesis first, tested on past prices (``backtest``), followed every day across the
whole universe (``daily``), and switched off when it stops working. The numbers go to
the AI opinion as base rates; the pages for the vault are generated from the same files.
"""
