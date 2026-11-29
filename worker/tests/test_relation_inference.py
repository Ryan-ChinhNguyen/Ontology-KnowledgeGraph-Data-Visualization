"""Proposing links for formats that declare none.

Only a SQL dump carries its own foreign keys. For CSV and JSON the links have
to come from the data, and a link proposed wrongly is worse than one missed:
the graph would assert a relationship nobody has.

The negative cases come first on purpose. They are what chose the guards.
"""

import json
from pathlib import Path

import pytest

from app.parsers.csv_parser import CsvParser
from app.parsers.json_parser import JsonParser
from app.services.relation_inference import infer_relationships


def csv_tables(tmp_path: Path, files: dict[str, str]):
    paths = []
    for name, text in files.items():
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        paths.append(str(path))
    return CsvParser().parse(paths)


def json_tables(tmp_path: Path, name: str, document) -> object:
    path = tmp_path / name
    path.write_text(json.dumps(document), encoding="utf-8")
    return JsonParser().parse([str(path)])


def links(data) -> list[tuple[str, str, str, str]]:
    infer_relationships(data)
    return [
        (link.from_table, link.from_column, link.to_table, link.to_column)
        for table in data.tables
        for link in table.relationships
    ]


class TestWhatItRefusesToPropose:
    def test_a_shared_column_that_is_not_an_identifier(self, tmp_path: Path) -> None:
        """`year` in one file is contained in `year` in another, and that is
        all it is. Containment alone proposes links between any two files that
        happen to share a vocabulary."""
        data = csv_tables(
            tmp_path,
            {
                "sales.csv": "year,amount\n2020,10\n2021,20\n2020,30\n",
                "targets.csv": "year,goal\n2019,5\n2020,10\n2021,15\n2022,20\n",
            },
        )

        assert links(data) == []

    @pytest.mark.parametrize("column", ["position", "quantity", "level"])
    def test_small_integers_that_share_a_name(self, tmp_path: Path, column: str) -> None:
        data = csv_tables(
            tmp_path,
            {
                "a.csv": f"{column},note\n1,x\n2,y\n1,z\n",
                "b.csv": f"{column},label\n1,one\n2,two\n3,three\n",
            },
        )

        assert links(data) == []

    def test_a_flag_column(self, tmp_path: Path) -> None:
        data = csv_tables(
            tmp_path,
            {
                "a.csv": "active,note\n0,x\n1,y\n0,z\n",
                "b.csv": "active,meaning\n0,no\n1,yes\n",
            },
        )

        assert links(data) == []

    def test_a_short_file_where_every_column_happens_to_be_unique(
        self, tmp_path: Path
    ) -> None:
        """Three rows make almost anything look like a key."""
        data = csv_tables(
            tmp_path,
            {
                "a.csv": "name,city\nAlice,Hanoi\nBob,Hue\nChi,HCM\n",
                "b.csv": "name,role\nAlice,admin\nBob,editor\nChi,viewer\n",
            },
        )

        assert links(data) == []

    def test_an_id_column_both_files_happen_to_have(self, tmp_path: Path) -> None:
        """Both are keys of their own table, so neither points at the other.
        Row 1 of one file is not row 1 of the other."""
        data = csv_tables(
            tmp_path,
            {
                "customers.csv": "id,name\n1,Alice\n2,Bob\n3,Chi\n",
                "orders.csv": "id,total\n1,10\n2,20\n",
            },
        )

        assert links(data) == []

    def test_a_child_column_that_is_entirely_empty(self, tmp_path: Path) -> None:
        """Nothing is contained in everything. An empty column would otherwise
        be proposed as a link to every key in the upload."""
        data = csv_tables(
            tmp_path,
            {
                "customers.csv": "customer_id,name\n1,Alice\n2,Bob\n3,Chi\n",
                "orders.csv": "order_id,customer_id\n10,\n11,\n12,\n",
            },
        )

        assert links(data) == []

    def test_two_parents_that_both_fit(self, tmp_path: Path) -> None:
        """With no way to choose, choosing is guessing."""
        data = csv_tables(
            tmp_path,
            {
                "orders.csv": "order_id,customer_id\n10,1\n11,2\n12,1\n",
                "customers.csv": "customer_id,name\n1,Alice\n2,Bob\n3,Chi\n",
                "people.csv": "customer_id,label\n1,one\n2,two\n3,three\n",
            },
        )

        assert links(data) == []

    def test_a_value_the_parent_does_not_have(self, tmp_path: Path) -> None:
        """One unmatched value means the column is not a key into that table.
        Containment is required in full, not mostly."""
        data = csv_tables(
            tmp_path,
            {
                "orders.csv": "order_id,customer_id\n10,1\n11,1\n12,99\n",
                "customers.csv": "customer_id,name\n1,Alice\n2,Bob\n3,Chi\n",
            },
        )

        assert links(data) == []

    def test_a_parent_column_that_repeats(self, tmp_path: Path) -> None:
        """Pointing at a column with duplicates names more than one row."""
        data = csv_tables(
            tmp_path,
            {
                "orders.csv": "order_id,customer_id\n10,1\n11,1\n12,2\n",
                "customers.csv": "customer_id,name\n1,Alice\n1,Alicia\n2,Bob\n",
            },
        )

        assert links(data) == []

    def test_a_table_never_points_at_itself(self, tmp_path: Path) -> None:
        """`manager_id` in a table called `managers` names that table's own
        key. A hierarchy inside one table is a real shape, and proposing it is
        deliberately not done: the cost is missing it, which is cheaper than a
        self-loop drawn on a guess."""
        data = csv_tables(
            tmp_path, {"managers.csv": "id,manager_id\n1,\n2,1\n3,1\n4,2\n"}
        )

        assert links(data) == []


class TestWhatItProposes:
    def test_a_role_named_column_pointing_at_a_table(self, tmp_path: Path) -> None:
        data = csv_tables(
            tmp_path,
            {
                "customers.csv": "id,name\n1,Alice\n2,Bob\n3,Chi\n",
                "orders.csv": "order_id,customer_id\n10,1\n11,2\n12,1\n",
            },
        )

        assert links(data) == [("orders", "customer_id", "customers", "id")]

    def test_a_plural_the_crude_rule_gets_wrong(self, tmp_path: Path) -> None:
        """`categories` does not singularise to `category` by dropping an s."""
        data = csv_tables(
            tmp_path,
            {
                "categories.csv": "id,label\n1,Tools\n2,Toys\n3,Books\n",
                "products.csv": "sku,category_id\nA-1,1\nA-2,2\nA-3,1\n",
            },
        )

        assert links(data) == [("products", "category_id", "categories", "id")]

    def test_a_shared_identifier_when_the_table_name_says_nothing(
        self, tmp_path: Path
    ) -> None:
        """An export names its files by timestamp, so the table name carries
        nothing. The shared identifier is all there is to go on."""
        data = csv_tables(
            tmp_path,
            {
                "inventory-1790747588753.csv": "sku,product\nA-1,Keyboard\nA-2,Mouse\nA-3,Dock\n",
                "orders-1790747588999.csv": "order_id,sku\n10,A-1\n11,A-2\n12,A-1\n",
            },
        )

        assert links(data) == [
            ("orders-1790747588999", "sku", "inventory-1790747588753", "sku")
        ]

    def test_json_record_sets_in_one_document(self, tmp_path: Path) -> None:
        data = json_tables(
            tmp_path,
            "export.json",
            {
                "customers": [{"id": 1}, {"id": 2}, {"id": 3}],
                "orders": [
                    {"order_id": 10, "customer_id": 1},
                    {"order_id": 11, "customer_id": 2},
                    {"order_id": 12, "customer_id": 1},
                ],
            },
        )

        assert links(data) == [("orders", "customer_id", "customers", "id")]

    def test_a_dotted_column_from_nested_json(self, tmp_path: Path) -> None:
        """Nesting flattens to `customer.id`, which names the same role as
        `customer_id` does."""
        path = tmp_path / "two.json"
        path.write_text(
            json.dumps(
                {
                    "customers": [{"id": 1}, {"id": 2}, {"id": 3}],
                    "orders": [
                        {"ref": 10, "customer": {"id": 1}},
                        {"ref": 11, "customer": {"id": 2}},
                        {"ref": 12, "customer": {"id": 1}},
                    ],
                }
            ),
            encoding="utf-8",
        )

        data = JsonParser().parse([str(path)])

        assert links(data) == [("orders", "customer.id", "customers", "id")]

    def test_a_two_row_lookup_table(self, tmp_path: Path) -> None:
        """A table of open and closed is small, not suspect. A minimum size
        for a parent was tried and removed: it refused this as readily as it
        refused a coincidence, and every coincidence it caught was already
        caught by the name having to read as an identifier."""
        data = csv_tables(
            tmp_path,
            {
                "statuses.csv": "id,label\n1,open\n2,closed\n",
                "tickets.csv": "ticket_id,status_id\n10,1\n11,2\n12,1\n",
            },
        )

        assert links(data) == [("tickets", "status_id", "statuses", "id")]

    def test_a_one_row_table_cannot_be_pointed_at(self, tmp_path: Path) -> None:
        """Not a rule of its own -- a child needs at least two distinct values,
        and two do not fit in one."""
        data = csv_tables(
            tmp_path,
            {
                "settings.csv": "id,value\n1,on\n",
                "uses.csv": "use_id,setting_id\n10,1\n11,1\n12,1\n",
            },
        )

        assert links(data) == []

    def test_the_proposal_is_marked_as_inferred(self, tmp_path: Path) -> None:
        """A link read from a dump and a link proposed from values are not the
        same claim, and whatever reads them has to be able to tell."""
        data = csv_tables(
            tmp_path,
            {
                "customers.csv": "id,name\n1,Alice\n2,Bob\n3,Chi\n",
                "orders.csv": "order_id,customer_id\n10,1\n11,2\n12,1\n",
            },
        )
        infer_relationships(data)

        link = next(link for t in data.tables for link in t.relationships)
        assert link.type == "INFERRED"
        # The role names the table, so the phrase does not repeat it.
        assert (link.name, link.inverse_name) == ("belongs to", "has many")
        # Observed uniqueness is evidence, not a declaration, so the field that
        # records what a source declared stays empty.
        assert link.cardinality == ""

    def test_codes_keep_their_leading_zeros_on_both_sides(self, tmp_path: Path) -> None:
        """The CSV reader keeps `007` as text. If the two sides were compared
        any other way, the link would not be found."""
        data = csv_tables(
            tmp_path,
            {
                "customers.csv": "id,name\n007,Alice\n042,Bob\n100,Chi\n",
                "orders.csv": "order_id,customer_id\n10,007\n11,042\n12,007\n",
            },
        )

        assert links(data) == [("orders", "customer_id", "customers", "id")]


class TestItNeverCompetesWithADeclaredLink:
    def test_a_dataset_that_already_has_links_is_left_alone(
        self, tmp_path: Path
    ) -> None:
        from app.parsers.base import Relationship

        data = csv_tables(
            tmp_path,
            {
                "customers.csv": "id,name\n1,Alice\n2,Bob\n3,Chi\n",
                "orders.csv": "order_id,customer_id\n10,1\n11,2\n12,1\n",
            },
        )
        declared = Relationship(
            from_table="orders", to_table="customers", type="FOREIGN_KEY"
        )
        next(t for t in data.tables if t.name == "orders").relationships.append(declared)

        infer_relationships(data)

        assert [link.type for t in data.tables for link in t.relationships] == [
            "FOREIGN_KEY"
        ]
