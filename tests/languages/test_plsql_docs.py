"""Tests for the text that PL/SQL comments give to a symbol."""

import pytest

from codetree.languages.plsql_docs import describe


@pytest.mark.parametrize(
    "comment, doc",
    [
        ("/** Saves the order. */", "Saves the order."),
        ("-- Saves the order", "Saves the order"),
        ("-- SHOP-12: Saves the order", "SHOP-12: Saves the order"),
        ("-- Save orders of a customer", "Save orders of a customer"),
        # in front of the text
        ("/****\n* Copyright (c) 2020 by Example   Project: SHOP\n****\n* <br/>\n* Function: saves the order\n*\n* 20200131 ab SHOP-12: creation\n****/", "saves the order"),
        ("/**\n* ($Rev: 123 $) <br/>\n* Saves the <b>order</b> <br/>\n*/", "Saves the order"),
        ("/**\n* @procedure save\n* @description Saves the order\n*/", "Saves the order"),
        ("/** SAVE(pnId): saves the order */", "saves the order"),
        ("-- procedure save - saves the order", "saves the order"),
        ("-- save \u2014 saves the order", "saves the order"),
        ("-- save\n-- saves the order", "saves the order"),
        ("/**\n* @param pnId id\n*   of the order\n*\n* Saves the order\n*/", "Saves the order"),
        # behind the text
        ("/** Saves the order\n*   and its lines. The caller commits. */", "Saves the order and its lines."),
        ("/** Saves the order (and its lines).  It does not commit. */", "Saves the order (and its lines)."),
        ("/** Saves the order of a customer, e.g. The first one. Commits. */", "Saves the order of a customer, e.g. The first one."),
        ("/** Saves all incl. Lines, max. 9.5 Tons and more than that. Commits. */", "Saves all incl. Lines, max. 9.5 Tons and more than that."),
        ("/**\n* Saves the order\n* @param pnId id\n*/", "Saves the order"),
        ("/**\n* Saves the order\n* Return: true\n*/", "Saves the order"),
        ("/**\n* Saves the order\n* 20200131 ab SHOP-12: creation\n*/", "Saves the order"),
        ("/**\n* Saves the order\n*\n* It has to be locked\n*/", "Saves the order"),
        ("/** Funktion: Speichert die Bestellung\n* Rückgabe: true */", "Speichert die Bestellung"),
        # nothing about the symbol
        ("/* save */", ""),
        ("-- Procedure save", ""),
        ("-- order_lines", ""),
        ("-- private procedures and functions", ""),
        ("-- ----------------", ""),
        ("/* Copyright 2020 */", ""),
        ("/** <Function description> */", ""),
        ("/** @param pnId id\n*   of the order\n* @return true */", ""),
        ("-- Author: Ann Example", ""),
        ("-- 20200131 ab SHOP-12: saves the lines, too", ""),
        ("-- 2020-01-31 ab: saves the lines, too", ""),
        ("-- 31.01.2020 ab: saves the lines, too", ""),
        ("-- yyyymmdd ab Creation", ""),
        ("-- ???????? ab Creation", ""),
        ("-- SHOP-12, SHOP-13: new parameter", ""),
        ("-- order_rec orders%rowtype;", ""),
        ("/** Gets value for column ordsave. */", ""),
    ],
)
def test_describe(comment, doc):
    assert describe(comment, "save") == doc


def test_describe_keeps_a_long_text_short():
    doc = describe("-- saves" + " the order" * 1000, "save")
    assert len(doc) < 310 and doc.endswith(" ...") and set(doc.split()) == {"saves", "the", "order", "..."}
