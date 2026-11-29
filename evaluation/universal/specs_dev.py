"""Development sets (used while improving the engine)."""
LOGISTICS = {"industry": "logistics", "declare": [], "tables": [
    {"t": "freight_customers", "n": 200, "m": ["customer", "client", "shipper"], "c": [("cust_id", "pk"), ("cust_name", "name"), ("country", "cat", ["JO", "SA", "AE"])]},
    {"t": "depots", "n": 15, "m": ["depot", "warehouse", "hub", "location", "terminal"], "c": [("depot_id", "pk"), ("depot_name", "name"), ("city", "cat", ["Amman", "Aqaba", "Dubai"])]},
    {"t": "vehicles", "n": 60, "m": ["vehicle", "truck", "fleet", "asset"], "c": [("veh_id", "pk"), ("plate_no", "code", "V"), ("capacity_kg", "int", 1000, 24000), ("home_depot", "fk", "depots")]},
    {"t": "drivers", "n": 80, "m": ["driver", "employee", "staff"], "c": [("drv_id", "pk"), ("drv_name", "name"), ("licence_class", "cat", ["B", "C", "E"])]},
    {"t": "consignments", "n": 3000, "m": ["consignment", "shipment", "freight", "order"],
     "c": [("cons_id", "pk"), ("cust_id", "fk", "freight_customers"), ("origin_depot", "fk", "depots"), ("dest_depot", "fk", "depots"), ("weight_kg", "int", 5, 9000), ("freight_charge", "amt", 20, 5000), ("booked_dt", "date", 300), ("cons_status", "cat", ["BOOKED", "INTRANSIT", "DELIVERED", "RETURNED"])]},
    {"t": "trips", "n": 700, "m": ["trip", "journey", "route", "run"], "c": [("trip_id", "pk"), ("veh_id", "fk", "vehicles"), ("drv_id", "fk", "drivers"), ("depart_ts", "ts"), ("arrive_ts", "ts")]},
    {"t": "trip_legs", "n": 3000, "m": ["leg", "consignment", "assignment", "trip", "link"], "c": [("leg_id", "pk"), ("trip_id", "fk", "trips"), ("cons_id", "fk", "consignments"), ("leg_seq", "int", 1, 5)]},
    {"t": "tracking_pings", "n": 6000, "m": ["tracking", "event", "gps", "position", "ping", "scan"], "c": [("ping_id", "pk"), ("trip_id", "fk", "trips"), ("ping_ts", "ts"), ("lat", "amt", 29, 33), ("lon", "amt", 34, 40)]},
    {"t": "fuel_log", "n": 1500, "m": ["fuel", "log", "refuel", "expense", "consumption"], "c": [("fuel_id", "pk"), ("veh_id", "fk", "vehicles"), ("litres", "amt", 20, 300), ("fuel_cost", "amt", 20, 400), ("fuel_dt", "date", 300)]},
    {"t": "tmp_route_calc", "n": 80, "m": ["temporary", "working", "staging", "calculation", "scratch"], "c": [("calc_id", "pk"), ("payload", "txt")]},
], "important": {"consignments.freight_charge": "monetary_amount", "consignments.booked_dt": "booking_date"},
 "questions": [["Total freight charge per customer", ["consignments", "freight_customers"], "easy"], ["Average trip duration per driver", ["trips", "drivers"], "medium"],
               ["Consignments delivered per destination depot", ["consignments", "depots"], "medium"], ["Fuel cost per vehicle home depot", ["fuel_log", "vehicles", "depots"], "hard"]]}

RETAIL = {"industry": "retail", "declare": ["basket_items"], "tables": [
    {"t": "shoppers", "n": 500, "m": ["shopper", "customer", "member", "loyalty"], "c": [("shopper_id", "pk"), ("full_name", "name"), ("joined_on", "date", 900), ("loyalty_tier", "cat", ["SILVER", "GOLD", "PLATINUM"])]},
    {"t": "stores", "n": 25, "m": ["store", "shop", "outlet", "branch", "location"], "c": [("store_id", "pk"), ("store_name", "name"), ("city", "cat", ["Amman", "Irbid", "Zarqa"])]},
    {"t": "sku_master", "n": 300, "m": ["product", "sku", "item", "catalog", "article"], "c": [("sku_id", "pk"), ("sku_desc", "name"), ("unit_price", "amt", 1, 400), ("dept", "cat", ["FOOD", "HOME", "TECH", "WEAR"])]},
    {"t": "baskets", "n": 4000, "m": ["basket", "receipt", "sale", "order", "transaction"], "c": [("basket_id", "pk"), ("shopper_id", "fk", "shoppers", 0.3), ("store_id", "fk", "stores"), ("sold_ts", "ts"), ("basket_total", "amt", 2, 900), ("pay_mode", "cat", ["CASH", "CARD", "WALLET"])]},
    {"t": "basket_items", "n": 12000, "m": ["line", "item", "basket", "detail"], "c": [("item_id", "pk"), ("basket_id", "fk", "baskets"), ("sku_id", "fk", "sku_master"), ("qty", "int", 1, 12), ("line_amt", "amt", 1, 500)]},
    {"t": "promo_rules", "n": 30, "m": ["promotion", "discount", "campaign", "offer", "rule"], "c": [("promo_id", "pk"), ("promo_name", "name"), ("disc_pct", "pct"), ("starts_on", "date", 300)]},
    {"t": "stock_levels", "n": 2000, "m": ["stock", "inventory", "level", "snapshot"], "c": [("stk_id", "pk"), ("store_id", "fk", "stores"), ("sku_id", "fk", "sku_master"), ("on_hand", "int", 0, 500), ("counted_on", "date", 100)]},
    {"t": "returns_log", "n": 400, "m": ["return", "refund"], "c": [("ret_id", "pk"), ("basket_id", "fk", "baskets"), ("ret_reason", "cat", ["DAMAGED", "WRONG", "CHANGED"]), ("ret_amt", "amt", 1, 400)]},
], "important": {"baskets.basket_total": "monetary_amount", "basket_items.line_amt": "monetary_amount"},
 "questions": [["Sales total per store city", ["baskets", "stores"], "medium"], ["Top selling products by department", ["basket_items", "sku_master"], "medium"],
               ["Average basket value per loyalty tier", ["baskets", "shoppers"], "medium"], ["Refund amount per store", ["returns_log", "baskets", "stores"], "hard"]]}

MANUF = {"industry": "manufacturing", "declare": [], "tables": [
    {"t": "mat_master", "n": 400, "m": ["material", "part", "component", "item", "product"], "c": [("mat_id", "pk"), ("mat_desc", "name"), ("uom", "cat", ["EA", "KG", "M"]), ("std_cost", "amt", 0.5, 900)]},
    {"t": "work_centres", "n": 20, "m": ["work centre", "work center", "machine", "production line", "resource", "station"], "c": [("wc_id", "pk"), ("wc_name", "name"), ("capacity_hrs", "int", 40, 168)]},
    {"t": "bom_lines", "n": 1500, "m": ["bill of material", "bom", "component", "structure", "assembly"], "c": [("bom_id", "pk"), ("parent_mat", "fk", "mat_master"), ("child_mat", "fk", "mat_master"), ("qty_per", "int", 1, 20)]},
    {"t": "work_orders", "n": 2500, "m": ["work order", "production order", "job", "manufacturing order"], "c": [("wo_id", "pk"), ("mat_id", "fk", "mat_master"), ("wc_id", "fk", "work_centres"), ("planned_qty", "int", 10, 1000), ("start_dt", "date", 300), ("wo_status", "cat", ["PLANNED", "RUNNING", "DONE", "HOLD"])]},
    {"t": "wo_confirmations", "n": 6000, "m": ["confirmation", "work order", "output", "operation", "progress"], "c": [("conf_id", "pk"), ("wo_id", "fk", "work_orders"), ("good_qty", "int", 0, 1000), ("scrap_qty", "int", 0, 50), ("conf_ts", "ts")]},
    {"t": "suppliers_m", "n": 60, "m": ["supplier", "vendor"], "c": [("sup_id", "pk"), ("sup_name", "name"), ("lead_days", "int", 1, 60)]},
    {"t": "po_headers", "n": 800, "m": ["purchase order", "procurement", "order"], "c": [("po_id", "pk"), ("sup_id", "fk", "suppliers_m"), ("po_dt", "date", 300), ("po_value", "amt", 100, 90000), ("po_ccy", "ccy")]},
    {"t": "qc_inspections", "n": 1200, "m": ["quality", "inspection", "qc", "defect", "test"], "c": [("insp_id", "pk"), ("wo_id", "fk", "work_orders"), ("insp_dt", "date", 300), ("defect_cnt", "int", 0, 12), ("insp_result", "cat", ["PASS", "FAIL"])]},
], "important": {"po_headers.po_value": "monetary_amount", "po_headers.po_ccy": "currency_code"},
 "questions": [["Scrap quantity per work centre", ["wo_confirmations", "work_orders", "work_centres"], "hard"], ["Open work orders by material", ["work_orders", "mat_master"], "easy"],
               ["Purchase order value per supplier", ["po_headers", "suppliers_m"], "easy"], ["Failed inspections by work centre", ["qc_inspections", "work_orders", "work_centres"], "hard"]]}

PAYMENTS = {"industry": "banking", "declare": [], "tables": [
    {"t": "remitter_party", "n": 250, "m": ["party", "customer", "remitter", "client", "sender"], "c": [("rmt_id", "pk"), ("rmt_name", "name"), ("rmt_kind", "cat", ["PERSON", "FIRM"])]},
    {"t": "beneficiary_book", "n": 300, "m": ["beneficiary", "payee", "counterpart", "recipient"], "c": [("ben_id", "pk"), ("ben_name", "name"), ("ben_iban", "code", "JO"), ("ben_ctry", "cat", ["JO", "AE", "DE"])]},
    {"t": "pay_orders", "n": 3000, "m": ["payment", "order", "transfer", "instruction"], "c": [("ord_id", "pk"), ("rmt_id", "fk", "remitter_party"), ("ben_id", "fk", "beneficiary_book"), ("ord_amt", "amt", 10, 90000), ("ord_ccy", "ccy"), ("value_date", "date", 300), ("ord_state", "cat", ["NEW", "SENT", "SETTLED", "RETURNED"])]},
    {"t": "settle_runs", "n": 120, "m": ["settlement", "batch", "run", "clearing"], "c": [("run_id", "pk"), ("scheme", "cat", ["RTGS", "ACH", "SWIFT"]), ("cutoff_ts", "ts"), ("run_total", "amt", 1e5, 9e6)]},
    {"t": "run_members", "n": 3000, "m": ["settlement", "batch", "member", "link", "item"], "c": [("run_id", "fk", "settle_runs"), ("ord_id", "fk", "pay_orders")]},
    {"t": "screening_hits", "n": 220, "m": ["screening", "sanction", "watchlist", "compliance", "alert", "match"], "c": [("hit_id", "pk"), ("ord_id", "fk", "pay_orders"), ("list_src", "cat", ["OFAC", "EU", "UN"]), ("score", "pct"), ("hit_state", "cat", ["OPEN", "CLEARED", "ESCALATED"])]},
    {"t": "fee_tariff", "n": 12, "m": ["fee", "tariff", "price", "charge"], "c": [("fee_id", "pk"), ("fee_desc", "name"), ("flat_amt", "amt", 0, 30)]},
], "important": {"pay_orders.ord_amt": "monetary_amount", "pay_orders.ord_ccy": "currency_code", "pay_orders.value_date": "value_date"},
 "questions": [["Settled payment volume per scheme", ["pay_orders", "run_members", "settle_runs"], "hard"], ["Open screening hits per beneficiary country", ["screening_hits", "pay_orders", "beneficiary_book"], "hard"],
               ["Payments per remitter", ["pay_orders", "remitter_party"], "easy"]]}

SPECS = {"dev_logistics": LOGISTICS, "dev_retail": RETAIL, "dev_manufacturing": MANUF, "dev_payments": PAYMENTS}
