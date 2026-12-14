"""원본 → 34컬럼 (Java MasterBuilder, sync.md 「컬럼별 채우는 곳」). 같은 원본이면 같은 결과 (순서 · 동점은 정렬로 고정).

  1. 행 고르기     영양성분DB(가공식품 · 상용제품) + 푸드QR(한국어 · 바코드당 최신 판, 영양성분DB 와 보고번호 · 바코드가 겹치면 뺌)
  2. 칸 채우기     report_no · 제품명 · 제조사 · 총내용량 · 영양성분 · 원재료 · 생산중단
  3. barcode      푸드QR 자기 바코드 > 보고번호로 푸드QR(영양+제조) > HACCP > I0490 > C005 > I2570,
                  없으면 제품명 + 제조사 (HACCP > C005 > I2570). 한 바코드가 여러 행에 걸리면 생산 중 1개일 때만 남김
  4. brand        영양성분DB 행만 — 묶음 대표 행 + 묶음 바코드 주인으로 brand_fn (brand 단계에서 BrandResolver 를 넣는다)
  5. category     categories 에서 가져옴 (분류 단계에서 분류표 · 규칙으로 채운 값을 넣는다)
  6. content_hash

입력 행은 받은 순서(먼저 → 나중)로 넣는다. 같은 키가 여러 번 나오면 나중 것을 쓴다.

메모리 (서버 909MB 를 api 와 나눠 쓴다)
  - 원본은 여러 번 돌 수 있는 것(목록 · build.Source)이면 된다. 목록으로 모으지 않고 돌면서 필요한 것만 남긴다
  - 바코드 찾기 표는 이번에 찾을 보고번호 · 제품명+제조사 키만 남긴다 (찾지 않을 키는 결과에 영향이 없다)
  - 푸드QR 영양은 행을 모아 두지 않고 받으면서 바로 영양성분 · 보고번호 · 총내용량을 채운다 (_Nutrition)
  - 행을 만들면 바로 다 계산된 칸(제품명 · 제조사 · 총내용량 · 영양성분 20칸)을, 원재료는 행이 정해진 뒤에 임시 SQLite
    파일(_Spill)에 내려 두고 CSV 를 쓸 때 한 줄씩 꺼낸다. 메모리에는 바코드 · 브랜드 · 분류처럼 행끼리 맞춰 봐야 하는 칸만 남긴다
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import weakref
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from itertools import chain
from dataclasses import dataclass, field

from .. import content_hash
from ..brand.names import NameRules, compact
from ..columns import NUTRIENT_COLUMNS
from ..jtext import jstrip
from . import grouping as grp
from .rules import (NUTRI_DB_FIELDS, NUTRIENTS, Amount, Basis, amount, amount_of, basis, company, digits, foodqr_nutrient_index,
                    format_number, gtin14, number, per100, report_no, text, whole)

Row = Mapping[str, str | None]

SOURCE_NUTRI_DB = "nutri_db"
SOURCE_FOODQR = "foodqr"
FOODQR_PREFIX = "FQR-"
KOREAN = "001"
HACCP_UNKNOWN = "알수없음"
_BAD_OWNER = re.compile(r"\d|특별시|광역시|www\.", re.ASCII)  # 바코드 주인에서 뺄 이름 (brand.md barcodeOwner)


@dataclass(frozen=True)
class BrandInput:
    """묶음 하나의 brand 계산 입력 (Java BrandResolver.Input)."""
    group_key: str
    product_name: str | None
    seller: str | None
    maker: str | None
    importer: str | None
    barcode_owner: str | None


@dataclass
class MasterInput:
    """원본에서 꺼낸 행(필드명 → 값)과 파이프라인이 보관하는 값.
    원본 칸은 여러 번 돌 수 있어야 한다 (목록, 또는 돌 때마다 state.db 를 다시 읽는 build.Source)."""
    nutri_db: Iterable[Row] = ()
    foodqr_list: Iterable[Row] = ()
    foodqr_nutrition: Iterable[Row] = ()
    foodqr_maker: Iterable[Row] = ()
    haccp: Iterable[Row] = ()
    c005: Iterable[Row] = ()
    i2570: Iterable[Row] = ()
    c002: Iterable[Row] = ()
    c006: Iterable[Row] = ()
    i0490: Iterable[Row] = ()
    discontinued: frozenset[str] = frozenset()               # I2852 품목보고번호 (report_no 로 맞춘 값)
    categories: Mapping[str, str | None] = field(default_factory=dict)  # master_id → 분류 코드
    stored_groups: Mapping[str, grp.Stored] = field(default_factory=dict)  # food_cd → 저장된 묶음


@dataclass
class Stats:
    nutri_rows: int = 0
    foodqr_rows: int = 0
    foodqr_excluded: int = 0
    with_barcode: int = 0
    barcode_by_name: int = 0
    barcode_cleared: int = 0
    with_ingredients: int = 0
    discontinued: int = 0
    with_brand: int = 0
    with_category: int = 0
    new_products: int = 0
    new_groups: int = 0


class _BrandSource(tuple):
    """영양성분DB 원본에서 묶음 · brand 에 쓰는 칸만 (원본 행 20칸을 브랜드 계산 때까지 들고 있지 않으려고).
    get 은 원본 행과 같다."""
    __slots__ = ()
    FIELDS = ("FOOD_NM_KR", "MAKER_NM", "Z10500", "SELLER_MANUFAC_NM", "IMP_MANUFAC_NM")
    _INDEX = {f: i for i, f in enumerate(FIELDS)}

    @classmethod
    def of(cls, r: Row) -> _BrandSource:
        return cls(r.get(f) for f in cls.FIELDS)

    def get(self, key: str, default=None):
        v = self[self._INDEX[key]]
        return default if v is None else v


class _Row:
    __slots__ = ("master_id", "source", "report_no", "name", "maker", "category", "brand",
                 "barcode", "serving", "per100", "discontinued", "nutri", "own_barcode")

    def __init__(self) -> None:
        self.report_no = self.name = self.maker = self.category = self.brand = None
        self.barcode = self.own_barcode = None
        self.serving: Amount | None = None
        self.per100: list[float | None] = [None] * NUTRIENTS
        self.discontinued = False
        self.nutri: _BrandSource | None = None  # 영양성분DB 원본 중 브랜드에 쓰는 칸, 푸드QR 은 None


@dataclass
class MasterResult:
    """계산 결과. 출력 행(master_id ~ content_hash 32칸)은 한꺼번에 들고 있지 않고 iter_rows() 로 하나씩 만든다
    (32만 행을 dict 로 다 들고 있으면 1GB 가까이 든다)."""
    grouping: grp.GroupingResult                # 새로 정한 묶음(assigned)은 저장해야 한다
    stats: Stats
    new_without_category: list[str]             # 분류가 없는 새 제품 master_id
    _rows: list[_Row] = field(default_factory=list, repr=False)
    _spill: _Spill | None = field(default=None, repr=False)

    def _joined(self) -> Iterator[tuple[_Row, str, str | None]]:
        """(행, 임시 파일에 둔 칸, 원재료) 를 순서대로."""
        for row, (data, ingredients) in zip(self._rows, self._spill.read(), strict=True):
            yield row, data, ingredients

    def iter_rows(self) -> Iterator[dict[str, str | None]]:
        """출력 행을 순서대로 하나씩. 값은 hash 와 같은 표기, 빈 값은 None."""
        for row, data, ingredients in self._joined():
            yield _to_map(row, data, ingredients)

    def rows_for(self, ids: Collection[str]) -> dict[str, dict[str, str | None]]:
        """ids 에 든 제품의 출력 행만 (master_id → 행)."""
        return {row.master_id: _to_map(row, data, ing) for row, data, ing in self._joined() if row.master_id in ids}

    def close(self) -> None:
        """임시 파일을 지운다. 이 뒤로는 행을 읽을 수 없다."""
        if self._spill is not None:
            self._spill.close()

    @property
    def rows(self) -> list[dict[str, str | None]]:
        """출력 행 전부 (테스트 · 작은 입력용 — 큰 입력은 iter_rows)."""
        return list(self.iter_rows())


def _no_brand(_: BrandInput) -> str | None:
    return None


class MasterBuilder:
    def __init__(self, rules: NameRules | None = None,
                 brand_fn: Callable[[BrandInput], str | None] = _no_brand) -> None:
        """rules: 회사 이름 정리(clean) — 바코드 주인 · 제품명+제조사 바코드 찾기에 쓴다. 지명 목록이 들어간 것.
        brand_fn: 묶음 하나의 brand (brand 단계의 BrandResolver.resolve)."""
        self.rules = rules or NameRules()
        self.brand_fn = brand_fn
        self._clean_cache: dict[str, str] = {}
        # 같은 글자에서 나온 숫자 · 총내용량은 한 객체를 같이 쓴다 (둘 다 바뀌지 않는 값이라 결과는 같고 메모리만 준다)
        self._number_cache: dict[str, float | None] = {}
        self._amount_cache: dict[str, Amount | None] = {}

    # ── 전체 ──────────────────────────────────────────────────────────────

    def build(self, inp: MasterInput) -> MasterResult:
        self._clean_cache.clear()
        self._number_cache.clear()
        self._amount_cache.clear()
        stats = Stats()

        # 1·2. 영양성분DB 행 — 같은 FOOD_CD 가 또 나오면 나중 것 (순서는 처음 나온 자리)
        nutri_by_id: dict[str, _Row] = {}
        for r in inp.nutri_db:
            fid = text(r.get("FOOD_CD"))
            if fid is None:
                continue
            if text(r.get("DB_GRP_NM")) != "가공식품" or text(r.get("DB_CLASS_NM")) != "상용제품":
                continue
            nutri_by_id[fid] = self._nutri_row(fid, r)
        nutri_rows: list[_Row] = list(nutri_by_id.values())
        del nutri_by_id
        # 다 계산된 칸은 임시 파일로 (CSV 를 쓸 때 꺼낸다). 순서 = 영양성분DB 행 → 푸드QR 후보 행
        spill = _Spill()
        spill.write_rows(nutri_rows, 0)

        # 1·2. 푸드QR 후보 행 (바코드는 아래에서 찾는다)
        foodqr_candidates = self._foodqr_candidates(inp)
        spill.write_rows(foodqr_candidates, len(nutri_rows))

        # 3. 바코드 찾기 표 — 이번에 찾을 보고번호 · 제품명+제조사 키만 남긴다
        candidates = nutri_rows + foodqr_candidates
        reports = {r.report_no for r in candidates if r.own_barcode is None and r.report_no is not None}
        names = {k for r in candidates if r.own_barcode is None and (k := self.name_key(r.name, r.maker)) is not None}
        del candidates
        by_report = [
            _barcodes_by_report(chain(inp.foodqr_nutrition, inp.foodqr_maker), "IMRPT_NO", "BRCD_NO", reports),
            _barcodes_by_report(inp.haccp, "prdlstReportNo", "barcode", reports),
            _barcodes_by_report(inp.i0490, "PRDLST_REPORT_NO", "BRCDNO", reports),
            _barcodes_by_report(inp.c005, "PRDLST_REPORT_NO", "BAR_CD", reports),
            _barcodes_by_report(inp.i2570, "PRDLST_REPORT_NO", "BRCD_NO", reports),
        ]
        by_name = [
            self._barcodes_by_name(inp.haccp, "prdlstNm", "manufacture", "barcode", names),
            self._barcodes_by_name(inp.c005, "PRDLST_NM", "BSSH_NM", "BAR_CD", names),
            self._barcodes_by_name(inp.i2570, "PRDT_NM", "CMPNY_NM", "BRCD_NO", names),
        ]
        del reports, names

        nutri_reports: set[str] = set()
        nutri_barcodes: set[str] = set()
        for row in nutri_rows:
            row.barcode = self._find_barcode(row, by_report, by_name, stats)
            if row.report_no is not None:
                nutri_reports.add(row.report_no)
            if row.barcode is not None:
                nutri_barcodes.add(row.barcode)

        # 1·2. 푸드QR 행 — 영양성분DB 와 보고번호 · 바코드가 겹치면 영양성분DB 쪽을 쓴다
        foodqr_rows: list[_Row] = []
        excluded: list[int] = []
        for i, row in enumerate(foodqr_candidates):
            row.barcode = self._find_barcode(row, by_report, by_name, stats)
            if (row.report_no is not None and row.report_no in nutri_reports) or \
                    (row.barcode is not None and row.barcode in nutri_barcodes):
                stats.foodqr_excluded += 1
                excluded.append(len(nutri_rows) + i)
                continue
            foodqr_rows.append(row)
        del foodqr_candidates, by_report, by_name, nutri_reports, nutri_barcodes
        spill.delete_rows(excluded)
        del excluded
        all_rows = nutri_rows + foodqr_rows
        for row in all_rows:
            row.name = row.maker = None  # 바코드 찾기에만 쓴다 (출력 값은 임시 파일에 있다)

        # 원재료 · 생산중단 — 원재료는 이번 행의 보고번호만 임시 파일에 (C002 > C006 > HACCP 순서로 꺼낸다)
        row_reports = {row.report_no for row in all_rows if row.report_no is not None}
        spill.write_ingredients(_INGREDIENTS_C002, _ingredient_rows(inp.c002, row_reports), latest=True)
        spill.write_ingredients(_INGREDIENTS_C006, _ingredient_rows(inp.c006, row_reports), latest=True)
        spill.write_ingredients(_INGREDIENTS_HACCP, _haccp_ingredient_rows(inp.haccp, row_reports), latest=False)
        del row_reports
        for row in all_rows:
            if row.report_no is not None:
                row.discontinued = row.report_no in inp.discontinued

        # 3. 한 바코드가 여러 행에 걸리면
        stats.barcode_cleared = resolve_barcode_conflicts(all_rows)

        # 4. brand
        grouping = self._assign_brands(nutri_rows, inp)
        for row in nutri_rows:
            row.nutri = None  # 브랜드에만 쓰는 원본 — 놓아 줘서 메모리를 돌려받는다

        # 5·6. 분류 · 집계 (출력 행은 MasterResult.iter_rows 에서 하나씩 만든다)
        new_without_category: list[str] = []
        for row in all_rows:
            known = row.master_id in inp.categories
            row.category = text(inp.categories.get(row.master_id))
            if not known:
                stats.new_products += 1
                if row.category is None:
                    new_without_category.append(row.master_id)
            stats.with_barcode += row.barcode is not None
            stats.discontinued += row.discontinued
            stats.with_brand += row.brand is not None
            stats.with_category += row.category is not None
        new_without_category.sort()
        stats.with_ingredients = spill.count_with_ingredients()
        stats.nutri_rows = len(nutri_rows)
        stats.foodqr_rows = len(foodqr_rows)
        stats.new_groups = sum(1 for a in grouping.assigned if a.representative)
        return MasterResult(grouping, stats, new_without_category, all_rows, spill)

    def _nutri_row(self, fid: str, r: Row) -> _Row:
        row = _Row()
        row.master_id = fid
        row.source = SOURCE_NUTRI_DB
        row.report_no = report_no(r.get("ITEM_REPORT_NO"))
        row.name = text(r.get("FOOD_NM_KR"))
        row.maker = text(r.get("MAKER_NM"))
        row.serving = self._amount(r.get("Z10500"))
        row.per100 = [self._number(r.get(f)) for f in NUTRI_DB_FIELDS]
        row.nutri = _BrandSource.of(r)
        return row

    # ── 푸드QR ────────────────────────────────────────────────────────────

    def _foodqr_candidates(self, inp: MasterInput) -> list[_Row]:
        """푸드QR 행 후보 (바코드 찾기 · 영양성분DB 와 겹침 빼기 전). 라벨관리번호 순서는 원본에 처음 나온 순서."""
        # 한국어 판만, 라벨관리번호당 마지막 줄
        by_elb: dict[str, Row] = {}
        for r in inp.foodqr_list:
            elb = text(r.get("ELB_MNG_NO"))
            if elb is None or text(r.get("LGG_CD")) != KOREAN:
                continue
            by_elb[elb] = r
        # 바코드당 최신 판 1개 (VLD_BGNG_YMD, VER_NO 최신). 바코드 없는 판은 모두 남긴다
        latest_by_barcode: dict[str, Row] = {}
        for r in by_elb.values():
            bc = text(r.get("BRCD_NO"))
            if bc is None:
                continue
            cur = latest_by_barcode.get(bc)
            if cur is None or _newer(r, cur):
                latest_by_barcode[bc] = r
        kept = [(elb, r) for elb, r in by_elb.items()
                if (bc := text(r.get("BRCD_NO"))) is None or latest_by_barcode.get(bc) is r]
        del latest_by_barcode
        # 목록 행에서 정하는 칸 (라벨관리번호 순서 = 원본에 처음 나온 순서)
        rows_by_elb: dict[str, _Row] = {}
        for elb, r in kept:
            row = _Row()
            row.master_id = FOODQR_PREFIX + elb
            row.source = SOURCE_FOODQR
            row.name = text(r.get("PRDCT_NM"))
            row.maker = text(r.get("BZENTY_NM"))   # 제조 행의 업소명이 있으면 아래에서 바꾼다
            row.serving = amount(r.get("CTV"))     # 없으면 영양 표시 묶음의 첫 행 기준량
            row.own_barcode = gtin14(text(r.get("BRCD_NO")))
            rows_by_elb[elb] = row
        del kept, by_elb
        # 영양 — 표시 묶음(NTRTN_INDCT_SN 가장 작은 것, 번호가 하나도 없으면 전부)의 행을 받은 순서대로 채운다
        nutrition: dict[str, _Nutrition] = {}
        for r in inp.foodqr_nutrition:
            elb = text(r.get("ELB_MNG_NO"))
            row = rows_by_elb.get(elb) if elb is not None else None
            if row is None:
                continue
            acc = nutrition.get(elb)
            if acc is None:
                acc = nutrition[elb] = _Nutrition(row.serving)
            acc.add(r)
        # 제조 — 라벨관리번호마다 나중 행의 (보고번호, 업소명)
        makers: dict[str, tuple[str | None, str | None]] = {}
        for r in inp.foodqr_maker:
            elb = text(r.get("ELB_MNG_NO"))
            if elb is not None and elb in rows_by_elb:
                makers[elb] = (report_no(r.get("IMRPT_NO")), text(r.get("BUES_NM")))

        rows: list[_Row] = []
        for elb, row in rows_by_elb.items():
            g = acc.group() if (acc := nutrition.pop(elb, None)) is not None else None
            mk = makers.get(elb)
            if g is not None:
                row.report_no = g.report
                row.serving = g.serving
                row.per100 = g.per100
            if row.report_no is None and mk is not None:
                row.report_no = mk[0]
            if mk is not None and mk[1] is not None:
                row.maker = mk[1]
            rows.append(row)
        return rows

    # ── 바코드 ────────────────────────────────────────────────────────────

    def _find_barcode(self, row: _Row, by_report, by_name, stats: Stats) -> str | None:
        if row.own_barcode is not None:
            return row.own_barcode
        if row.report_no is not None:
            for m in by_report:
                g = m.get(row.report_no)
                if g is not None:
                    return g
        key = self.name_key(row.name, row.maker)
        if key is not None:
            for m in by_name:
                g = m.get(key)
                if g is not None:
                    stats.barcode_by_name += 1
                    return g
        return None

    def _barcodes_by_name(self, rows: Iterable[Row], name_f: str, maker_f: str, bc_f: str,
                          only: Collection[str] | None = None) -> dict[str, str]:
        """제품명+제조사 키 → 그 키의 바코드 중 가장 작은 것. only 가 있으면 그 키만 남긴다."""
        m: dict[str, str] = {}
        for r in rows:
            g = gtin14(r.get(bc_f))
            if g is None:
                continue
            key = self.name_key(r.get(name_f), r.get(maker_f))
            if key is not None and (only is None or key in only):
                _keep_min(m, key, g)
        return m

    def name_key(self, name: str | None, maker: str | None) -> str | None:
        """제품명 + 제조사 일치 키 — compact(제품명) | compact(clean(제조사)). 둘 중 하나라도 비면 None."""
        n = compact(text(name))
        mk = text(maker)
        if not n or mk is None:
            return None
        c = compact(self._clean(mk))
        return f"{n}|{c}" if c else None

    # ── brand ─────────────────────────────────────────────────────────────

    def _assign_brands(self, nutri_rows: list[_Row], inp: MasterInput) -> grp.GroupingResult:
        # 880 바코드 앞 9자리 (보고번호별, C005)
        # 보고번호마다 앞 9자리 목록 (겹친 것은 한 번, 정렬한 tuple — 집합보다 메모리가 적고 쓰는 쪽 결과는 같다)
        collect: dict[str, set[str]] = defaultdict(set)
        shared: dict[str, str] = {}
        for r in inp.c005:
            rn = report_no(r.get("PRDLST_REPORT_NO"))
            p = prefix880(r.get("BAR_CD"))
            if rn is not None and p is not None:
                collect[rn].add(shared.setdefault(p, p))
        prefixes_by_report: dict[str, tuple[str, ...]] = {rn: tuple(sorted(ps)) for rn, ps in collect.items()}
        del collect, shared
        # 880 번호 주인표 (brand.md 조회표 4) — 판매원이 있는 행만, 앞 9자리별 판매원 다수결
        votes: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for row in nutri_rows:
            seller = company(row.nutri.get("SELLER_MANUFAC_NM"))
            if seller is None or row.report_no is None:
                continue
            owner = self._clean(seller)
            for p in prefixes_by_report.get(row.report_no, ()):
                votes[p][owner] += 1
        owner_of_prefix = {p: _most_common(v) for p, v in votes.items()}

        # 묶음
        members = [grp.Member(r.master_id, r.nutri.get("FOOD_NM_KR"), r.nutri.get("MAKER_NM"), r.nutri.get("Z10500"))
                   for r in nutri_rows]
        by_id = {r.master_id: r for r in nutri_rows}
        grouping = grp.assign(members, inp.stored_groups)

        rows_of_group: dict[str, list[_Row]] = defaultdict(list)
        for row in nutri_rows:
            rows_of_group[grouping.group_of[row.master_id]].append(row)

        for g, rows in rows_of_group.items():
            rep = by_id[grouping.representative_of[g]]
            owners: dict[str, int] = defaultdict(int)
            seen: set[str] = set()
            for row in rows:
                if row.report_no is None:
                    continue
                for p in sorted(prefixes_by_report.get(row.report_no, ())):
                    if p in seen:
                        continue
                    seen.add(p)
                    o = owner_of_prefix.get(p)
                    if o is not None and not _BAD_OWNER.search(o):
                        owners[o] += 1
            r = rep.nutri
            # 회사 이름 칸의 「해당없음」은 없는 것으로 넘긴다 (그대로 넘기면 「해당없음」이 브랜드가 된다)
            brand = self.brand_fn(BrandInput(g, r.get("FOOD_NM_KR"), company(r.get("SELLER_MANUFAC_NM")),
                                             company(r.get("MAKER_NM")), company(r.get("IMP_MANUFAC_NM")),
                                             _most_common(owners) if owners else None))
            for row in rows:
                row.brand = text(brand)
        return grouping

    def _number(self, raw: str | None) -> float | None:
        if raw is None:
            return None
        if raw not in self._number_cache:
            self._number_cache[raw] = number(raw)
        return self._number_cache[raw]

    def _amount(self, raw: str | None) -> Amount | None:
        if raw is None:
            return None
        if raw not in self._amount_cache:
            self._amount_cache[raw] = amount(raw)
        return self._amount_cache[raw]

    def _clean(self, raw: str) -> str:
        c = self._clean_cache.get(raw)
        if c is None:
            c = self.rules.clean(raw)
            if not c or not jstrip(c):
                c = jstrip(raw)
            self._clean_cache[raw] = c
        return c


# ── 함수 ──────────────────────────────────────────────────────────────────

def _newer(a: Row, b: Row) -> bool:
    """a 가 b 보다 새 판인가 — VLD_BGNG_YMD, 같으면 VER_NO."""
    da, db = digits(a.get("VLD_BGNG_YMD")), digits(b.get("VLD_BGNG_YMD"))
    if da != db:
        return da > db
    va, vb = number(a.get("VER_NO")), number(b.get("VER_NO"))
    return (-1 if va is None else va) > (-1 if vb is None else vb)


class _NutritionGroup:
    """표시 묶음 하나의 영양 행을 받은 순서대로 넣어 채운 값 — 보고번호(첫 번째로 있는 것), 총내용량, 100g당 영양성분."""
    __slots__ = ("serving", "report", "per100", "empty")

    def __init__(self, list_serving: Amount | None) -> None:
        self.serving = list_serving   # 목록 행의 총내용량. 없으면 첫 영양 행의 기준량으로 정한다
        self.report: str | None = None
        self.per100: list[float | None] = [None] * NUTRIENTS
        self.empty = True

    def add(self, n: Row) -> None:
        if self.empty:
            self.empty = False
            if self.serving is None:
                self.serving = amount_of(n.get("NTRTN_INDCT_TCT"), n.get("NTRTN_INDCT_TCD"))
        if self.report is None:
            self.report = report_no(n.get("IMRPT_NO"))
        idx = foodqr_nutrient_index(n.get("NIRWMT_NM"))
        v = number(n.get("CTA"))
        if idx < 0 or v is None or self.per100[idx] is not None:
            return
        basis_amount = amount_of(n.get("NTRTN_INDCT_TCT"), n.get("NTRTN_INDCT_TCD"))
        basis_number = basis_amount.value if basis_amount is not None else number(n.get("NTRTN_INDCT_TCT"))
        b = basis(n.get("NTRTN_INDCT_CD"), basis_number)
        if b is Basis.PER_100:
            amt = None
        elif b is Basis.TOTAL:
            amt = basis_number if basis_number is not None else (self.serving.value if self.serving else None)
        else:
            unit = amount_of(n.get("NTRTN_ICUT_CTV"), n.get("NTRTN_ICUT_CVUCD"))
            u = unit.value if unit is not None else number(n.get("NTRTN_ICUT_CTV"))
            amt = u if u is not None else basis_number
        self.per100[idx] = per100(v, b, amt)


class _Nutrition:
    """한 라벨관리번호의 영양 행. 표시 묶음이 여럿이면 NTRTN_INDCT_SN 가장 작은 것만 쓰고, 번호가 하나도 없으면 전부 쓴다.
    더 작은 번호가 나오면 그때까지 채운 것을 버리고 새로 채운다 — 영양 행을 모아 두지 않으려고."""
    __slots__ = ("list_serving", "sn", "numbered", "unnumbered")

    def __init__(self, list_serving: Amount | None) -> None:
        self.list_serving = list_serving
        self.sn: float | None = None
        self.numbered: _NutritionGroup | None = None     # 지금까지 가장 작은 번호의 묶음
        self.unnumbered: _NutritionGroup | None = None   # 번호 없는 행 — 번호 있는 행이 하나라도 나오면 쓰지 않는다

    def add(self, r: Row) -> None:
        s = number(r.get("NTRTN_INDCT_SN"))
        if s is None:
            if self.sn is None:
                if self.unnumbered is None:
                    self.unnumbered = _NutritionGroup(self.list_serving)
                self.unnumbered.add(r)
        elif self.sn is None or s < self.sn:
            self.sn = s
            self.numbered = _NutritionGroup(self.list_serving)
            self.numbered.add(r)
            self.unnumbered = None
        elif s == self.sn:
            self.numbered.add(r)

    def group(self) -> _NutritionGroup | None:
        return self.numbered if self.sn is not None else self.unnumbered


def _keep_min(m: dict[str, str], key: str, g: str) -> None:
    cur = m.get(key)
    if cur is None or g < cur:
        m[key] = g


def _barcodes_by_report(rows: Iterable[Row], report_f: str, bc_f: str,
                        only: Collection[str] | None = None) -> dict[str, str]:
    """보고번호 → 그 보고번호의 바코드 중 가장 작은 것 (여럿이면 가장 작은 것을 쓰므로 그것만 남긴다).
    only 가 있으면 그 보고번호만 남긴다."""
    m: dict[str, str] = {}
    for r in rows:
        rn = report_no(r.get(report_f))
        if rn is None or (only is not None and rn not in only):
            continue
        g = gtin14(r.get(bc_f))
        if g is not None:
            _keep_min(m, rn, g)
    return m


def resolve_barcode_conflicts(rows: list[_Row]) -> int:
    """한 바코드가 여러 행에 걸리면: 생산 중 2개 이상 → 모두 비움, 생산 중 1개 → 그 행만 남김, 생산중단끼리 → 모두 비움.
    반환: 비운 행 수."""
    by_barcode: dict[str, list[_Row]] = defaultdict(list)
    for r in rows:
        if r.barcode is not None:
            by_barcode[r.barcode].append(r)
    cleared = 0
    for holders in by_barcode.values():
        if len(holders) < 2:
            continue
        active = [r for r in holders if not r.discontinued]
        for r in holders:
            if len(active) == 1 and active[0] is r:
                continue
            r.barcode = None
            cleared += 1
    return cleared


def _ingredient_rows(rows: Iterable[Row], only: Collection[str]) -> Iterator[tuple[str, str, str]]:
    """C002 · C006 → (보고번호, CHNG_DT 숫자, 원재료) 를 받은 순서대로. only 의 보고번호만, 원재료가 없는 행은 버린다
    보고번호마다 CHNG_DT 최신(같으면 나중에 받은 것)은 _Spill.write_ingredients 가 고른다."""
    for r in rows:
        rn = report_no(r.get("PRDLST_REPORT_NO"))
        if rn is None or rn not in only:
            continue
        raw = text(r.get("RAWMTRL_NM"))
        if raw is not None:
            yield rn, digits(r.get("CHNG_DT")), raw


def _haccp_ingredient_rows(rows: Iterable[Row], only: Collection[str]) -> Iterator[tuple[str, str, str]]:
    """HACCP → (보고번호, "", 원재료). 「알수없음」은 버린다. 같은 보고번호는 나중 것."""
    for r in rows:
        rn = report_no(r.get("prdlstReportNo"))
        if rn is None or rn not in only:
            continue
        raw = text(r.get("rawmtrl"))
        if raw is not None and raw != HACCP_UNKNOWN:
            yield rn, "", raw


_INGREDIENTS_C002, _INGREDIENTS_C006, _INGREDIENTS_HACCP = 0, 1, 2  # 원재료를 꺼내는 순서
_SPILL_BATCH = 5_000


class _Spill:
    """출력 행 중 다 계산된 칸과 원재료를 두는 임시 SQLite 파일. 닫으면(또는 버려지면) 지운다.
    행 하나는 json 배열 [제품명, 제조사, 총내용량, 영양성분 10칸, 영양성분 100g당 10칸] — 값은 _to_map 에 그대로 들어간다."""

    def __init__(self) -> None:
        fd, self.path = tempfile.mkstemp(prefix="nuti-build-", suffix=".db")
        os.close(fd)
        self.conn = sqlite3.connect(self.path)
        self.conn.execute("PRAGMA journal_mode=OFF")
        self.conn.execute("PRAGMA synchronous=OFF")
        self.conn.execute("CREATE TABLE out_rows(seq INTEGER PRIMARY KEY, report_no TEXT, data TEXT NOT NULL)")
        self.conn.execute("CREATE TABLE ingredients(report_no TEXT NOT NULL, src INTEGER NOT NULL, changed TEXT NOT NULL, "
                          "raw TEXT NOT NULL, PRIMARY KEY (report_no, src)) WITHOUT ROWID")
        self._finalizer = weakref.finalize(self, _Spill._remove, self.conn, self.path)

    @staticmethod
    def _remove(conn: sqlite3.Connection, path: str) -> None:
        conn.close()
        try:
            os.remove(path)
        except OSError:
            pass

    def close(self) -> None:
        self._finalizer()

    def write_rows(self, rows: list[_Row], start: int) -> None:
        """행마다 다 계산된 칸을 순서 번호 start, start+1, … 로 쓰고 총내용량 · 영양성분은 메모리에서 놓아 준다
        (제품명 · 제조사는 바코드 찾기에 더 쓴다)."""
        def items() -> Iterator[tuple[int, str | None, str]]:
            for i, row in enumerate(rows):
                yield start + i, row.report_no, json.dumps(_static_values(row), ensure_ascii=False)
                row.serving = row.per100 = None
        self._many("INSERT INTO out_rows(seq, report_no, data) VALUES (?,?,?)", items())

    def delete_rows(self, seqs: Iterable[int]) -> None:
        """출력하지 않을 행 (영양성분DB 와 겹친 푸드QR 행)."""
        self._many("DELETE FROM out_rows WHERE seq = ?", ((seq,) for seq in seqs))

    def write_ingredients(self, src: int, rows: Iterable[tuple[str, str, str]], *, latest: bool) -> None:
        """같은 보고번호가 또 나오면: latest 면 CHNG_DT 가 같거나 더 새것일 때만, 아니면 늘 나중 것으로 바꾼다."""
        cond = " WHERE excluded.changed >= ingredients.changed" if latest else ""
        self._many("INSERT INTO ingredients(report_no, src, changed, raw) VALUES (?,?,?,?) "
                   "ON CONFLICT(report_no, src) DO UPDATE SET changed = excluded.changed, raw = excluded.raw" + cond,
                   ((rn, src, d, raw) for rn, d, raw in rows))

    def _many(self, sql: str, items: Iterable[tuple]) -> None:
        batch: list[tuple] = []
        for item in items:
            batch.append(item)
            if len(batch) >= _SPILL_BATCH:
                self.conn.executemany(sql, batch)
                batch.clear()
        self.conn.executemany(sql, batch)
        self.conn.commit()

    def count_with_ingredients(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM out_rows o WHERE EXISTS "
                                 "(SELECT 1 FROM ingredients i WHERE i.report_no = o.report_no)").fetchone()[0]

    def read(self) -> Iterator[tuple[str, str | None]]:
        """(다 계산된 칸 json, 원재료) 를 행 순서대로."""
        return iter(self.conn.execute(
            "SELECT o.data, (SELECT i.raw FROM ingredients i WHERE i.report_no = o.report_no ORDER BY i.src LIMIT 1) "
            "FROM out_rows o ORDER BY o.seq"))


def _static_values(row: _Row) -> list[str | None]:
    """다 계산된 칸 — 제품명, 제조사, 총내용량, 영양성분(총량) 10칸, 영양성분 100g당 10칸 (_to_map 과 같은 표기)."""
    values: list[str | None] = [row.name, row.maker, row.serving.format() if row.serving else None]
    values += [format_number(whole(row.per100[i], row.serving)) for i in range(len(NUTRIENT_COLUMNS))]
    values += [format_number(row.per100[i]) for i in range(len(NUTRIENT_COLUMNS))]
    return values


def prefix880(raw: str | None) -> str | None:
    """880 으로 시작하는 바코드(13자리 기준)의 앞 9자리. 아니면 None."""
    d = digits(raw)
    if len(d) == 14 and d[0] == "0":
        d = d[1:]
    return d[:9] if len(d) >= 9 and d.startswith("880") else None


def _most_common(counts: Mapping[str, int]) -> str:
    """가장 많은 것. 같으면 이름 순으로 앞."""
    return min(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]


def _to_map(row: _Row, data: str, ingredients: str | None) -> dict[str, str | None]:
    """data: _Spill 에 둔 다 계산된 칸 (_static_values 의 json)."""
    name, maker, serving, *nutrients = json.loads(data)
    n = len(NUTRIENT_COLUMNS)
    m: dict[str, str | None] = {
        "master_id": row.master_id,
        "barcode": row.barcode,
        "report_no": row.report_no,
        "source": row.source,
        "product_name": name,
        "brand": row.brand,
        "category": row.category,
        "maker": maker,
        "ingredients": ingredients,
        "serving_size": serving,
    }
    for i, c in enumerate(NUTRIENT_COLUMNS):
        m[c] = nutrients[i]
    for i, c in enumerate(NUTRIENT_COLUMNS):
        m[c + "_per_100g"] = nutrients[n + i]
    m["is_discontinued"] = content_hash.format_bool(row.discontinued)
    m["content_hash"] = content_hash.compute(m)
    return m