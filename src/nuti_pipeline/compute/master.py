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
  행은 파이썬 객체로 들고 있지 않고 계산용 임시 SQLite 파일(_Work)의 rows 표에 바로 쓴다. 행끼리 맞춰 보는 계산
  (바코드 찾기 · 겹치는 푸드QR 빼기 · 한 바코드 여러 행 · 묶음 · 바코드 주인)은 그 파일 안에서 SQL 로 한다.
  - 원본은 여러 번 돌 수 있는 것(목록 · build.Source)이면 된다. 돌면서 필요한 값만 표에 쓴다
  - 파이썬은 회사 이름 정리 · 정규화처럼 SQL 로 못 하는 값만 만든다 (바코드 찾기 키, 묶음 세 값, 바코드 주인 이름)
  - 푸드QR 은 5만여 행이라 메모리에서 만들고(영양 행은 모으지 않고 받으면서 채움 — _Nutrition) 표에 쓴다
  - CSV 는 MasterResult.iter_rows 가 표에서 한 줄씩 꺼내 만든다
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
    discontinued: Iterable[str] = frozenset()                # I2852 품목보고번호 (report_no 로 맞춘 값)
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


class _Row:
    """푸드QR 행을 표에 쓰기 전까지 (영양성분DB 행은 바로 표에 쓴다)."""
    __slots__ = ("master_id", "source", "report_no", "name", "maker", "serving", "per100", "own_barcode")

    def __init__(self) -> None:
        self.report_no = self.name = self.maker = self.own_barcode = None
        self.serving: Amount | None = None
        self.per100: list[float | None] = [None] * NUTRIENTS


@dataclass
class MasterResult:
    """계산 결과. 출력 행(master_id ~ content_hash 32칸)은 계산용 임시 파일에 있고 iter_rows() 로 하나씩 만든다.
    다 쓰면 close() — 임시 파일을 지운다."""
    stats: Stats
    new_without_category: list[str]             # 분류가 없는 새 제품 master_id
    _work: _Work = field(repr=False)

    def iter_rows(self) -> Iterator[dict[str, str | None]]:
        """출력 행을 순서대로 하나씩. 값은 hash 와 같은 표기, 빈 값은 None."""
        for r in self._work.conn.execute(_OUTPUT + " ORDER BY r.seq"):
            yield _to_map(r)

    def rows_for(self, ids: Collection[str]) -> dict[str, dict[str, str | None]]:
        """ids 에 든 제품의 출력 행만 (master_id → 행)."""
        out: dict[str, dict[str, str | None]] = {}
        for mid in ids:
            r = self._work.conn.execute(_OUTPUT + " WHERE r.master_id = ?", (mid,)).fetchone()
            if r is not None:
                out[mid] = _to_map(r)
        return out

    def assigned(self) -> Iterator[grp.Assigned]:
        """새로 정한 묶음 (food_cd 순서) — 저장할 것."""
        return grp.assigned_rows(self._work.conn)

    def count_group_keys(self, keys: Iterable[str]) -> int:
        """keys 중 이번 묶음 키에 있는 것의 수 (쿠팡 보정 · 11-12 고침 키가 몇 개 맞는지)."""
        return sum(1 for k in set(keys)
                   if self._work.conn.execute("SELECT 1 FROM members WHERE group_key = ? LIMIT 1", (k,)).fetchone())

    @property
    def grouping(self) -> grp.GroupingResult:
        """묶음 전체 (테스트 · 작은 입력용 — 32만 행을 dict 로 만든다)."""
        conn = self._work.conn
        return grp.GroupingResult(dict(conn.execute("SELECT food_cd, group_key FROM members")),
                                  dict(conn.execute(grp.REPRESENTATIVES)), list(self.assigned()))

    @property
    def rows(self) -> list[dict[str, str | None]]:
        """출력 행 전부 (테스트 · 작은 입력용 — 큰 입력은 iter_rows)."""
        return list(self.iter_rows())

    def close(self) -> None:
        """임시 파일을 지운다. 이 뒤로는 행을 읽을 수 없다."""
        self._work.close()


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
        work = _Work()
        conn = work.conn

        # 1·2. 행 — 영양성분DB(같은 FOOD_CD 는 나중 것, 순서는 처음 나온 자리) → 푸드QR 후보
        work.many(_UPSERT_ROW, _UPSERT_MEMBER, self._nutri_rows(inp))
        work.many(_UPSERT_ROW, None, ((self._row_values(r, inp.categories, None), None)
                                      for r in self._foodqr_candidates(inp)))
        conn.execute("CREATE INDEX ix_rows_report ON rows(report_no)")
        conn.execute("CREATE INDEX ix_rows_name_key ON rows(name_key)")

        # 원본 한 번씩 돌며 표 채우기 — 바코드 찾기 표 · 원재료 · 880 앞 9자리 (표의 행에 쓰는 보고번호 · 키만)
        b = _Batches(conn)
        for r in chain(inp.foodqr_nutrition, inp.foodqr_maker):
            b.report_barcode(0, r.get("IMRPT_NO"), r.get("BRCD_NO"))
        for r in inp.haccp:
            b.report_barcode(1, r.get("prdlstReportNo"), r.get("barcode"))
            if (g := gtin14(r.get("barcode"))) is not None:
                b.name_barcode(0, self.name_key(r.get("prdlstNm"), r.get("manufacture")), g)
            raw = text(r.get("rawmtrl"))
            if raw is not None and raw != HACCP_UNKNOWN:
                b.ingredient(_INGREDIENTS_HACCP, r.get("prdlstReportNo"), "", raw, latest=False)
        for r in inp.i0490:
            b.report_barcode(2, r.get("PRDLST_REPORT_NO"), r.get("BRCDNO"))
        for r in inp.c005:
            b.report_barcode(3, r.get("PRDLST_REPORT_NO"), r.get("BAR_CD"))
            if (g := gtin14(r.get("BAR_CD"))) is not None:
                b.name_barcode(1, self.name_key(r.get("PRDLST_NM"), r.get("BSSH_NM")), g)
            b.prefix(r.get("PRDLST_REPORT_NO"), r.get("BAR_CD"))
        for r in inp.i2570:
            b.report_barcode(4, r.get("PRDLST_REPORT_NO"), r.get("BRCD_NO"))
            if (g := gtin14(r.get("BRCD_NO"))) is not None:
                b.name_barcode(2, self.name_key(r.get("PRDT_NM"), r.get("CMPNY_NM")), g)
        for src, rows in ((_INGREDIENTS_C002, inp.c002), (_INGREDIENTS_C006, inp.c006)):
            for r in rows:
                raw = text(r.get("RAWMTRL_NM"))
                if raw is not None:
                    b.ingredient(src, r.get("PRDLST_REPORT_NO"), digits(r.get("CHNG_DT")), raw, latest=True)
        b.flush()
        work.many_plain("INSERT OR IGNORE INTO discontinued(report_no) SELECT ? WHERE EXISTS "
                        "(SELECT 1 FROM rows WHERE report_no = ?)", ((rn, rn) for rn in inp.discontinued))

        # 3. 바코드 — 자기 바코드 > 보고번호(우선순위 순서) > 제품명+제조사
        conn.execute("UPDATE rows SET barcode = COALESCE(own_barcode, "
                     "(SELECT b.gtin FROM report_barcode b WHERE b.report_no = rows.report_no ORDER BY b.prio LIMIT 1))")
        stats.barcode_by_name = conn.execute(
            "UPDATE rows SET barcode = (SELECT b.gtin FROM name_barcode b WHERE b.key = rows.name_key ORDER BY b.prio LIMIT 1) "
            "WHERE barcode IS NULL AND name_key IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM name_barcode b WHERE b.key = rows.name_key)").rowcount
        conn.execute("CREATE INDEX ix_rows_barcode ON rows(barcode)")

        # 1. 영양성분DB 와 보고번호 · 바코드가 겹치는 푸드QR 은 뺀다
        stats.foodqr_excluded = conn.execute(
            f"DELETE FROM rows WHERE source = '{SOURCE_FOODQR}' AND ("
            f"report_no IN (SELECT report_no FROM rows WHERE source = '{SOURCE_NUTRI_DB}' AND report_no IS NOT NULL) OR "
            f"barcode IN (SELECT barcode FROM rows WHERE source = '{SOURCE_NUTRI_DB}' AND barcode IS NOT NULL))").rowcount

        # 2. 생산중단
        conn.execute("UPDATE rows SET discontinued = 1 WHERE report_no IN (SELECT report_no FROM discontinued)")

        # 3. 한 바코드가 여러 행에 걸리면: 생산 중 1개면 그 행만 남기고, 아니면 모두 비운다
        conn.execute("INSERT INTO shared_barcode(barcode, active) SELECT barcode, SUM(discontinued = 0) FROM rows "
                     "WHERE barcode IS NOT NULL GROUP BY barcode HAVING COUNT(*) >= 2")
        stats.barcode_cleared = conn.execute(
            "UPDATE rows SET barcode = NULL WHERE barcode IN (SELECT barcode FROM shared_barcode) AND NOT "
            "(discontinued = 0 AND (SELECT s.active FROM shared_barcode s WHERE s.barcode = rows.barcode) = 1)").rowcount

        # 4. brand
        self._assign_brands(work, inp)

        # 5·6. 집계 (출력 행은 MasterResult.iter_rows 에서 하나씩 만든다)
        conn.commit()
        one = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
        stats.nutri_rows = one(f"SELECT COUNT(*) FROM rows WHERE source = '{SOURCE_NUTRI_DB}'")
        stats.foodqr_rows = one(f"SELECT COUNT(*) FROM rows WHERE source = '{SOURCE_FOODQR}'")
        stats.with_barcode = one("SELECT COUNT(*) FROM rows WHERE barcode IS NOT NULL")
        stats.discontinued = one("SELECT COUNT(*) FROM rows WHERE discontinued = 1")
        stats.with_brand = one("SELECT COUNT(*) FROM rows WHERE brand IS NOT NULL")
        stats.with_category = one("SELECT COUNT(*) FROM rows WHERE category IS NOT NULL")
        stats.new_products = one("SELECT COUNT(*) FROM rows WHERE known = 0")
        stats.with_ingredients = one("SELECT COUNT(*) FROM rows r WHERE EXISTS "
                                     "(SELECT 1 FROM ingredients i WHERE i.report_no = r.report_no)")
        stats.new_groups = one("SELECT COUNT(*) FROM members WHERE new_rep = 1")
        new_without_category = [m for (m,) in conn.execute(
            "SELECT master_id FROM rows WHERE known = 0 AND category IS NULL ORDER BY master_id")]
        return MasterResult(stats, new_without_category, work)

    # ── 행 ────────────────────────────────────────────────────────────────

    def _nutri_rows(self, inp: MasterInput) -> Iterator[tuple[tuple, tuple | None]]:
        """영양성분DB 가공식품 · 상용제품 행 → (rows 표 값, members 표 값)."""
        for r in inp.nutri_db:
            fid = text(r.get("FOOD_CD"))
            if fid is None:
                continue
            if text(r.get("DB_GRP_NM")) != "가공식품" or text(r.get("DB_CLASS_NM")) != "상용제품":
                continue
            row = _Row()
            row.master_id = fid
            row.source = SOURCE_NUTRI_DB
            row.report_no = report_no(r.get("ITEM_REPORT_NO"))
            row.name = text(r.get("FOOD_NM_KR"))
            row.maker = text(r.get("MAKER_NM"))
            row.serving = self._amount(r.get("Z10500"))
            row.per100 = [self._number(r.get(f)) for f in NUTRI_DB_FIELDS]
            seller = company(r.get("SELLER_MANUFAC_NM"))
            brand = (self._clean(seller) if seller is not None else None,
                     r.get("FOOD_NM_KR"), seller, company(r.get("MAKER_NM")), company(r.get("IMP_MANUFAC_NM")))
            member = grp.member_row(grp.Member(fid, r.get("FOOD_NM_KR"), r.get("MAKER_NM"), r.get("Z10500")),
                                    inp.stored_groups.get(fid))
            yield self._row_values(row, inp.categories, brand), member

    def _row_values(self, row: _Row, categories: Mapping[str, str | None], brand: tuple | None) -> tuple:
        """rows 표 한 줄 (_ROW_COLUMNS 순서). brand: 영양성분DB 행만 (바코드 주인 이름, 대표 행으로 쓸 때 brand_fn 입력 4칸)."""
        key = self.name_key(row.name, row.maker) if row.own_barcode is None else None
        lookup = getattr(categories, "lookup", None)  # build.CategoryMap — state.db 를 한 번만 찾는다
        if lookup is not None:
            known, category = lookup(row.master_id)
        else:
            known, category = row.master_id in categories, categories.get(row.master_id)
        return (row.master_id, row.source, row.report_no, row.own_barcode, key,
                text(category), int(known), *(brand or (None,) * 5),
                json.dumps(_static_values(row), ensure_ascii=False))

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

    def name_key(self, name: str | None, maker: str | None) -> str | None:
        """제품명 + 제조사 일치 키 — compact(제품명) | compact(clean(제조사)). 둘 중 하나라도 비면 None."""
        n = compact(text(name))
        mk = text(maker)
        if not n or mk is None:
            return None
        c = compact(self._clean(mk))
        return f"{n}|{c}" if c else None

    # ── brand ─────────────────────────────────────────────────────────────

    def _assign_brands(self, work: _Work, inp: MasterInput) -> None:
        conn = work.conn
        # 880 번호 주인표 (brand.md 조회표 4) — 판매원이 있는 행만, 앞 9자리별 판매원 다수결
        def owners() -> Iterator[tuple[str, str]]:
            prefix, counts = None, {}
            for p, owner, n in conn.execute(
                    "SELECT c.prefix, r.seller_owner, COUNT(*) FROM rows r JOIN prefix880 c ON c.report_no = r.report_no "
                    f"WHERE r.source = '{SOURCE_NUTRI_DB}' AND r.seller_owner IS NOT NULL "
                    "GROUP BY c.prefix, r.seller_owner ORDER BY c.prefix"):
                if p != prefix:
                    if counts:
                        yield prefix, _most_common(counts)
                    prefix, counts = p, {}
                counts[owner] = n
            if counts:
                yield prefix, _most_common(counts)
        work.many_plain("INSERT INTO prefix_owner(prefix, owner) VALUES (?, ?)", list(owners()))

        # 묶음
        key_taken = getattr(inp.stored_groups, "has_group_key", None)
        if key_taken is None:
            key_taken = {s.group_key for s in inp.stored_groups.values()}.__contains__
        grp.assign_members(conn, key_taken)

        # 묶음 바코드 주인 — 묶음 행들의 880 앞 9자리(겹친 것은 한 번)마다 주인을 세어 가장 많은 것
        def group_owners() -> Iterator[tuple[str, str]]:
            group, counts = None, defaultdict(int)
            for g, owner in conn.execute(_GROUP_OWNERS):
                if g != group:
                    if counts:
                        yield group, _most_common(counts)
                    group, counts = g, defaultdict(int)
                if not _BAD_OWNER.search(owner):
                    counts[owner] += 1
            if counts:
                yield group, _most_common(counts)
        work.many_plain("INSERT INTO group_owner(group_key, owner) VALUES (?, ?)", group_owners())

        # 묶음마다 brand — 묶음 대표 행 + 묶음 바코드 주인. 묶음이 처음 나온 순서로
        def brands() -> Iterator[tuple[str, str | None]]:
            for g, name, seller, maker, importer, owner in conn.execute(_GROUP_REPRESENTATIVES):
                yield g, text(self.brand_fn(BrandInput(g, name, seller, maker, importer, owner)))
        work.many_plain("INSERT INTO group_brand(group_key, brand) VALUES (?, ?)", brands())
        conn.execute("UPDATE rows SET brand = (SELECT b.brand FROM members m JOIN group_brand b ON b.group_key = m.group_key "
                     f"WHERE m.food_cd = rows.master_id) WHERE source = '{SOURCE_NUTRI_DB}'")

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


# ── 계산용 임시 파일 ──────────────────────────────────────────────────────

_ROW_COLUMNS = ("master_id", "source", "report_no", "own_barcode", "name_key", "category", "known",
                "seller_owner", "b_name", "b_seller", "b_maker", "b_importer", "data")
# 같은 master_id 가 또 나오면 값만 나중 것으로 (순서 seq 는 처음 나온 자리)
_UPSERT_ROW = (f"INSERT INTO rows({', '.join(_ROW_COLUMNS)}) VALUES ({', '.join('?' * len(_ROW_COLUMNS))}) "
               f"ON CONFLICT(master_id) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in _ROW_COLUMNS[1:])}")
_UPSERT_MEMBER = "INSERT OR REPLACE INTO members(food_cd, triple, stored_key, stored_rep) VALUES (?, ?, ?, ?)"

_WORK_SCHEMA = """
CREATE TABLE rows (
    seq           INTEGER PRIMARY KEY,       -- 출력 순서 (영양성분DB → 푸드QR, 처음 나온 순서)
    master_id     TEXT NOT NULL UNIQUE,
    source        TEXT NOT NULL,
    report_no     TEXT,
    own_barcode   TEXT,                      -- 푸드QR 자기 바코드
    name_key      TEXT,                      -- 제품명+제조사 바코드 찾기 키 (자기 바코드가 없는 행만)
    category      TEXT,
    known         INTEGER NOT NULL,          -- 분류표에 있는 제품인가
    seller_owner  TEXT,                      -- 영양성분DB: 바코드 주인표에 쓸 판매원 이름 (clean)
    b_name        TEXT,                      -- 영양성분DB: 묶음 대표 행일 때 brand_fn 입력 (제품명 · 판매원 · 제조사 · 수입원)
    b_seller      TEXT,
    b_maker       TEXT,
    b_importer    TEXT,
    data          TEXT NOT NULL,             -- _static_values 의 json
    barcode       TEXT,
    discontinued  INTEGER NOT NULL DEFAULT 0,
    brand         TEXT
);
CREATE TABLE report_barcode (report_no TEXT, prio INTEGER, gtin TEXT NOT NULL, PRIMARY KEY (report_no, prio)) WITHOUT ROWID;
CREATE TABLE name_barcode (key TEXT, prio INTEGER, gtin TEXT NOT NULL, PRIMARY KEY (key, prio)) WITHOUT ROWID;
CREATE TABLE ingredients (report_no TEXT, src INTEGER, changed TEXT NOT NULL, raw TEXT NOT NULL,
                          PRIMARY KEY (report_no, src)) WITHOUT ROWID;
CREATE TABLE prefix880 (report_no TEXT, prefix TEXT, PRIMARY KEY (report_no, prefix)) WITHOUT ROWID;
CREATE TABLE prefix_owner (prefix TEXT PRIMARY KEY, owner TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE group_owner (group_key TEXT PRIMARY KEY, owner TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE group_brand (group_key TEXT PRIMARY KEY, brand TEXT) WITHOUT ROWID;
CREATE TABLE discontinued (report_no TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE shared_barcode (barcode TEXT PRIMARY KEY, active INTEGER NOT NULL) WITHOUT ROWID;
""" + grp.MEMBERS_SCHEMA

# 묶음마다 대표 행의 brand_fn 입력 — 묶음이 처음 나온 순서
_GROUP_REPRESENTATIVES = (
    "SELECT g.group_key, r.b_name, r.b_seller, r.b_maker, r.b_importer, o.owner FROM ("
    "  SELECT m.group_key, MIN(r2.seq) AS first,"
    "         COALESCE(MIN(CASE WHEN m.stored_rep = 1 OR m.new_rep = 1 THEN m.food_cd END), MIN(m.food_cd)) AS rep"
    "  FROM members m JOIN rows r2 ON r2.master_id = m.food_cd GROUP BY m.group_key"
    ") g JOIN rows r ON r.master_id = g.rep LEFT JOIN group_owner o ON o.group_key = g.group_key ORDER BY g.first")
# 묶음마다 880 앞 9자리(겹친 것은 한 번)의 주인 — 묶음 순서로
_GROUP_OWNERS = (
    "SELECT x.group_key, o.owner FROM (SELECT DISTINCT m.group_key, c.prefix FROM members m "
    "JOIN rows r ON r.master_id = m.food_cd JOIN prefix880 c ON c.report_no = r.report_no) x "
    "JOIN prefix_owner o ON o.prefix = x.prefix ORDER BY x.group_key")
# 출력 한 줄 — 원재료는 C002 > C006 > HACCP
_OUTPUT = ("SELECT r.master_id, r.barcode, r.report_no, r.source, r.brand, r.category, r.discontinued, r.data, "
           "(SELECT i.raw FROM ingredients i WHERE i.report_no = r.report_no ORDER BY i.src LIMIT 1) FROM rows r")

_INGREDIENTS_C002, _INGREDIENTS_C006, _INGREDIENTS_HACCP = 0, 1, 2  # 원재료를 꺼내는 순서
_BATCH = 5_000


class _Work:
    """계산용 임시 SQLite 파일. 닫으면(또는 버려지면 · 프로그램이 끝나면) 지운다."""

    def __init__(self) -> None:
        fd, self.path = tempfile.mkstemp(prefix="nuti-build-", suffix=".db")
        os.close(fd)
        self.conn = sqlite3.connect(self.path)
        self.conn.execute("PRAGMA journal_mode=OFF")
        self.conn.execute("PRAGMA synchronous=OFF")
        self.conn.executescript(_WORK_SCHEMA)
        self._finalizer = weakref.finalize(self, _Work._remove, self.conn, self.path)

    @staticmethod
    def _remove(conn: sqlite3.Connection, path: str) -> None:
        conn.close()
        try:
            os.remove(path)
        except OSError:
            pass

    def close(self) -> None:
        self._finalizer()

    def many(self, sql: str, sql2: str | None, items: Iterable[tuple[tuple, tuple | None]]) -> None:
        """(sql 값, sql2 값) 을 차례대로 — 두 표에 한 줄씩 같이 쓸 때. sql2 값이 None 이면 sql 만."""
        a: list[tuple] = []
        b: list[tuple] = []
        for x, y in items:
            a.append(x)
            if y is not None:
                b.append(y)
            if len(a) >= _BATCH:
                self.conn.executemany(sql, a)
                if sql2 is not None:
                    self.conn.executemany(sql2, b)
                a.clear()
                b.clear()
        self.conn.executemany(sql, a)
        if sql2 is not None:
            self.conn.executemany(sql2, b)
        self.conn.commit()

    def many_plain(self, sql: str, items: Iterable[tuple]) -> None:
        self.many(sql, None, ((x, None) for x in items))


class _Batches:
    """원본을 돌며 표에 쓸 값을 모아 _BATCH 줄마다 쓴다. 표의 행에 쓰는 보고번호 · 키만 남긴다 (WHERE EXISTS)."""
    REPORT = ("INSERT INTO report_barcode(report_no, prio, gtin) SELECT ?, ?, ? "
              "WHERE EXISTS (SELECT 1 FROM rows WHERE report_no = ?) "
              "ON CONFLICT(report_no, prio) DO UPDATE SET gtin = excluded.gtin WHERE excluded.gtin < report_barcode.gtin")
    NAME = ("INSERT INTO name_barcode(key, prio, gtin) SELECT ?, ?, ? "
            "WHERE EXISTS (SELECT 1 FROM rows WHERE name_key = ?) "
            "ON CONFLICT(key, prio) DO UPDATE SET gtin = excluded.gtin WHERE excluded.gtin < name_barcode.gtin")
    # 같은 출처에 같은 보고번호가 또 나오면: C002 · C006 은 CHNG_DT 가 같거나 새것일 때, HACCP 은 늘 나중 것
    INGREDIENT = ("INSERT INTO ingredients(report_no, src, changed, raw) SELECT ?, ?, ?, ? "
                  "WHERE EXISTS (SELECT 1 FROM rows WHERE report_no = ?) "
                  "ON CONFLICT(report_no, src) DO UPDATE SET changed = excluded.changed, raw = excluded.raw")
    LATEST = " WHERE excluded.changed >= ingredients.changed"
    PREFIX = ("INSERT OR IGNORE INTO prefix880(report_no, prefix) SELECT ?, ? "
              f"WHERE EXISTS (SELECT 1 FROM rows WHERE report_no = ? AND source = '{SOURCE_NUTRI_DB}')")

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.pending: dict[str, list[tuple]] = {}

    def _add(self, sql: str, values: tuple) -> None:
        rows = self.pending.setdefault(sql, [])
        rows.append(values)
        if len(rows) >= _BATCH:
            self.conn.executemany(sql, rows)
            rows.clear()

    def report_barcode(self, prio: int, raw_report: str | None, raw_barcode: str | None) -> None:
        rn = report_no(raw_report)
        if rn is None:
            return
        g = gtin14(raw_barcode)
        if g is not None:
            self._add(self.REPORT, (rn, prio, g, rn))

    def name_barcode(self, prio: int, key: str | None, gtin: str) -> None:
        if key is not None:
            self._add(self.NAME, (key, prio, gtin, key))

    def ingredient(self, src: int, raw_report: str | None, changed: str, raw: str, *, latest: bool) -> None:
        rn = report_no(raw_report)
        if rn is not None:
            self._add(self.INGREDIENT + (self.LATEST if latest else ""), (rn, src, changed, raw, rn))

    def prefix(self, raw_report: str | None, raw_barcode: str | None) -> None:
        rn = report_no(raw_report)
        p = prefix880(raw_barcode)
        if rn is not None and p is not None:
            self._add(self.PREFIX, (rn, p, rn))

    def flush(self) -> None:
        for sql, rows in self.pending.items():
            self.conn.executemany(sql, rows)
        self.pending.clear()
        self.conn.commit()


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


def _to_map(r: tuple) -> dict[str, str | None]:
    """_OUTPUT 한 줄 → 출력 행."""
    master_id, barcode, report, source, brand, category, discontinued, data, ingredients = r
    name, maker, serving, *nutrients = json.loads(data)
    n = len(NUTRIENT_COLUMNS)
    m: dict[str, str | None] = {
        "master_id": master_id,
        "barcode": barcode,
        "report_no": report,
        "source": source,
        "product_name": name,
        "brand": brand,
        "category": category,
        "maker": maker,
        "ingredients": ingredients,
        "serving_size": serving,
    }
    for i, c in enumerate(NUTRIENT_COLUMNS):
        m[c] = nutrients[i]
    for i, c in enumerate(NUTRIENT_COLUMNS):
        m[c + "_per_100g"] = nutrients[n + i]
    m["is_discontinued"] = content_hash.format_bool(bool(discontinued))
    m["content_hash"] = content_hash.compute(m)
    return m
