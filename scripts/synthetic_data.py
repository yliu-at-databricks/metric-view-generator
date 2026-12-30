#!/usr/bin/env python3
"""DDL and synthetic data for the source tables behind the healthcare test views.

The metric views generated from ``tests/fixtures/healthcare`` read 26 tables
(``clinical.ed_visits``, ``finance.claims``, ...). This script defines those
tables once and produces from that definition, in the catalog you choose:

* ``ddl.sql``:  CREATE SCHEMA IF NOT EXISTS + CREATE OR REPLACE TABLE for each table
* ``data.sql``: INSERT statements with deterministic synthetic rows

Both files run as-is in the Databricks SQL editor. ``--load`` runs them on a SQL
warehouse instead (same auth options as deploy_metric_views.py).

The data is internally consistent: events happen in a plausible order, IDs line
up across joined tables (admissions -> nursing units -> facilities, encounter
facts -> encounter financials, surgical cases -> anesthesia / episode facts),
and every literal the views test for ('VOID', 'ADMIT', 'DENIED', 'CRITICAL',
'CANCELLED', ...) occurs. ``--seed`` makes it reproducible.

    python scripts/synthetic_data.py --catalog dev_hls --out build/testdata
    python scripts/synthetic_data.py --catalog dev_hls --scale 0.2 --load --warehouse-id ID

The fixture specs name the ``hls`` catalog in their ``source:`` keys. To use the
data from another catalog, deploy with
``deploy_metric_views.py --rename-catalog hls=<catalog>``. With ``--schema S`` all
tables go in the one schema ``<catalog>.S``; deploy with
``--rename-schema 'hls.*=<catalog>.S'``.
"""

from __future__ import annotations

import argparse
import math
import os
import random
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

START = datetime(2026, 1, 1)
END = datetime(2026, 12, 29)
BATCH_ROWS = 500

Row = Dict[str, object]


@dataclass
class Table:
    name: str  # schema.table
    comment: str
    columns: List[Tuple[str, str]]  # (name, SQL type)
    generate: Callable[["Gen"], Iterable[Row]]
    rows: List[Row] = field(default_factory=list)

    @property
    def schema(self) -> str:
        return self.name.split(".")[0]


# --- random helpers --------------------------------------------------------------


class Gen:
    """Random helpers plus the rows of tables generated earlier (for joins)."""

    def __init__(self, seed: int, scale: float):
        self.r = random.Random(seed)
        self.scale = scale
        self.tables: Dict[str, List[Row]] = {}
        self.patients = [
            (f"P{i:06d}", self.age(), self.r.choice(["F", "F", "M", "M", "f", "m", "U"]))
            for i in range(1, self.n(3000) + 1)
        ]
        # Primary payer is a property of the patient; None means self-pay.
        self.payer = {pid: self.payer_for(age) for pid, age, _ in self.patients}

    def n(self, base: int) -> int:
        return max(5, int(base * self.scale))

    def chance(self, p: float) -> bool:
        return self.r.random() < p

    def pick(self, weighted: Dict[str, float]) -> str:
        return self.r.choices(list(weighted), weights=list(weighted.values()))[0]

    def age(self) -> int:
        band = self.pick({"infant": 3, "child": 12, "teen": 6, "adult": 50, "senior": 29})
        lo, hi = {"infant": (0, 0), "child": (1, 12), "teen": (13, 17),
                  "adult": (18, 64), "senior": (65, 98)}[band]
        return self.r.randint(lo, hi)

    def payer_for(self, age: int) -> Optional[str]:
        if age >= 65:
            weights = {"Medicare": 85, "Commercial": 10, "": 5}
        elif age < 18:
            weights = {"Medicaid": 45, "Commercial": 50, "": 5}
        else:
            weights = {"Commercial": 60, "Medicaid": 22, "Medicare": 4, "": 14}
        return self.pick(weights) or None

    def ts(self, start: datetime = START, end: datetime = END) -> datetime:
        """Timestamp in [start, end), weighted toward daytime hours."""
        day = start + timedelta(days=self.r.randrange(max(1, (end - start).days)))
        hour = self.r.choices(range(24), weights=[2, 1, 1, 1, 1, 2, 4, 7, 9, 10, 10, 10,
                                                 9, 9, 9, 8, 8, 7, 6, 5, 4, 3, 3, 2])[0]
        return day.replace(hour=hour, minute=self.r.randrange(60), second=self.r.randrange(60))

    def mins(self, median: float, spread: float = 0.5, lo: float = 1) -> timedelta:
        """Log-normal duration in minutes: long right tail like real wait times."""
        return timedelta(minutes=max(lo, median * math.exp(self.r.gauss(0, spread))))

    def money(self, median: float, spread: float = 0.6) -> float:
        return round(median * math.exp(self.r.gauss(0, spread)), 2)

    def patient(self) -> Tuple[str, int, str]:
        return self.r.choice(self.patients)


# --- table generators --------------------------------------------------------------

FACILITIES = [("F01", "Riverside Medical Center", "Springfield"),
              ("F02", "Northgate Community Hospital", "Shelbyville"),
              ("F03", "St. Brigid Children's Hospital", "Springfield")]

UNITS = [  # unit_id, unit_name, service_line, facility_id, beds
    ("U01", "4 West Med-Surg", "Medicine", "F01", 32), ("U02", "5 East Cardiac", "Cardiology", "F01", 28),
    ("U03", "6 North Ortho", "Orthopedics", "F01", 24), ("U04", "MICU", "Critical Care", "F01", 16),
    ("U05", "Labor & Delivery", "Women's Health", "F01", 18), ("U06", "3 South Oncology", "Oncology", "F01", 22),
    ("U07", "2 West Med-Surg", "Medicine", "F02", 30), ("U08", "Step-Down", "Cardiology", "F02", 14),
    ("U09", "Neuro ICU", "Critical Care", "F02", 12), ("U10", "Rehab Unit", "Rehabilitation", "F02", 20),
    ("U11", "Peds Med-Surg", "Pediatrics", "F03", 26), ("U12", "PICU", "Critical Care", "F03", 10),
]


def facilities(g: Gen):
    for fid, name, city in FACILITIES:
        yield {"facility_id": fid, "facility_name": name, "city": city}


def nursing_units(g: Gen):
    for uid, name, line, fid, beds in UNITS:
        yield {"unit_id": uid, "unit_name": name, "service_line": line, "facility_id": fid, "bed_count": beds}


def ed_visits(g: Gen):
    for i in range(1, g.n(4000) + 1):
        pid, age, _ = g.patient()
        esi = int(g.pick({"1": 1, "2": 12, "3": 45, "4": 32, "5": 10}))
        arrival = g.ts()
        lwbs = esi >= 3 and g.chance(0.04)
        seen = None if lwbs else arrival + g.mins(25 if esi <= 2 else 45, 0.7)
        disposition = "LWBS" if lwbs else g.pick({"DISCHARGE": 70, "ADMIT": 22 if esi <= 3 else 6, "TRANSFER": 3})
        decision = seen + g.mins(150, 0.5) if disposition == "ADMIT" else None
        if lwbs:
            departure = arrival + g.mins(90, 0.5)
        elif decision:
            departure = decision + g.mins(180, 0.7)  # boarding time
        else:
            departure = seen + g.mins(120, 0.6)
        yield {"visit_id": f"V{i:07d}", "patient_id": pid, "age_years": age, "arrival_ts": arrival,
               "provider_seen_ts": seen, "admit_decision_ts": decision, "departure_ts": departure,
               "esi_level": esi, "disposition": disposition, "left_without_being_seen": lwbs,
               "payer_category": g.payer[pid], "visit_status": "VOID" if g.chance(0.02) else "COMPLETE"}


def chest_pain_encounters(g: Gen):
    for i in range(1, g.n(600) + 1):
        pid, _, _ = g.patient()
        arrival = g.ts()
        dx = g.pick({"STEMI": 8, "NSTEMI": 15, "Unstable angina": 12, "Non-cardiac chest pain": 65})
        order = arrival + g.mins(8, 0.6)
        yield {"encounter_id": f"CP{i:06d}", "patient_id": pid, "arrival_ts": arrival,
               "provider_seen_ts": arrival + g.mins(12 if dx == "STEMI" else 20, 0.6),
               "troponin_order_ts": order, "troponin_result_ts": order + g.mins(55, 0.4),
               "balloon_ts": arrival + g.mins(70, 0.35) if dx == "STEMI" else None,
               "discharge_dx_group": dx}


def admissions(g: Gen):
    adult_units = [u for u in UNITS if u[3] != "F03" and u[0] not in ("U05",)]
    peds_units = [u for u in UNITS if u[3] == "F03"]
    for i in range(1, g.n(2500) + 1):
        pid, age, gender = g.patient()
        unit = g.r.choice(peds_units if age < 18 else adult_units)
        admit = g.ts(END - timedelta(days=364))
        los_days = max(0.3, g.r.lognormvariate(math.log(3.5), 0.7))
        discharge = admit + timedelta(days=los_days)
        if discharge > END:  # still in house
            discharge = None
        discharge = discharge.replace(hour=g.r.choices(range(8, 21), weights=[2, 4, 6, 8, 9, 10, 10, 9, 7, 5, 3, 2, 1])[0]) if discharge else None
        if discharge and discharge <= admit:
            discharge = admit + timedelta(hours=6)
        if discharge is None:
            dispo = None
        elif age >= 65:
            dispo = g.pick({"Home": 45, "Home health": 22, "SNF": 22, "Inpatient rehab": 6, "Expired": 3, "AMA": 2})
        else:
            dispo = g.pick({"Home": 78, "Home health": 10, "SNF": 3, "Inpatient rehab": 3, "Expired": 1, "AMA": 5})
        yield {"admission_id": f"A{i:07d}", "patient_id": pid, "age_years": age, "gender_code": gender,
               "unit_id": unit[0], "admit_ts": admit, "discharge_ts": discharge,
               "discharged_before_noon": bool(discharge and discharge.hour < 12),
               "readmit_within_30d": g.chance(0.13 if age >= 65 else 0.08),
               "avoidable_days": g.r.choices([0, 0, 0, 0, 1, 1, 2, 3])[0] if discharge else None,
               "discharge_disposition": dispo, "payer_category": g.payer[pid]}


def icu_stays(g: Gen):
    adm = [a for a in g.tables["clinical.admissions"] if a["unit_id"] in ("U04", "U09", "U12")]
    for i, a in enumerate(adm, 1):
        icu_in = a["admit_ts"] + g.mins(120, 0.8)
        out = icu_in + timedelta(days=max(0.5, g.r.lognormvariate(math.log(2.8), 0.6)))
        if a["discharge_ts"]:  # keep the ICU stay inside the admission
            icu_in = min(icu_in, a["admit_ts"] + (a["discharge_ts"] - a["admit_ts"]) / 4)
            out = min(out, a["discharge_ts"])
        vent = g.chance(0.35)
        yield {"icu_stay_id": f"ICU{i:06d}", "admission_id": a["admission_id"], "icu_in_ts": icu_in,
               "icu_out_ts": out, "on_ventilator": vent, "expired_in_icu": g.chance(0.14 if vent else 0.05)}


def stroke_alerts(g: Gen):
    for i in range(1, g.n(300) + 1):
        arrival = g.ts()
        kind = g.pick({"Ischemic": 62, "Hemorrhagic": 13, "TIA": 12, "Stroke mimic": 13})
        tpa = arrival + g.mins(50, 0.35) if kind == "Ischemic" and g.chance(0.45) else None
        yield {"alert_id": f"SA{i:05d}", "stroke_type": kind, "arrival_ts": arrival,
               "alert_ts": arrival + g.mins(6, 0.5),
               "ct_start_ts": arrival + g.mins(22, 0.4), "tpa_ts": tpa,
               "tpa_within_60_min": bool(tpa and (tpa - arrival) <= timedelta(minutes=60))}


def deliveries(g: Gen):
    for i in range(1, g.n(900) + 1):
        csec = g.chance(0.31)
        decision = g.ts() if csec else None
        incision = decision + g.mins(22, 0.5) if csec else None
        delivered = incision + g.mins(8, 0.3) if csec else g.ts()
        weight = int(g.r.gauss(3350, 520))
        method = (g.pick({"Planned cesarean": 55, "Unplanned cesarean": 45}) if csec
                  else g.pick({"Spontaneous vaginal": 85, "Operative vaginal": 8, "VBAC": 7}))
        yield {"delivery_id": f"D{i:06d}", "delivery_ts": delivered, "delivery_method": method, "is_cesarean": csec,
               "csection_decision_ts": decision, "incision_ts": incision, "birth_weight_g": weight,
               "newborn_to_nicu": g.chance(0.35 if weight < 2500 else 0.06)}


REGIMENS = {"Breast": ["AC-T", "TCHP", "Pembrolizumab"], "Lung": ["Carboplatin/Pemetrexed", "Pembrolizumab"],
            "Colorectal": ["FOLFOX", "FOLFIRI"], "Lymphoma": ["R-CHOP"], "Prostate": ["Docetaxel"]}


def infusion_visits(g: Gen):
    for i in range(1, g.n(1500) + 1):
        pid, _, _ = g.patient()
        site = g.pick({"Breast": 30, "Lung": 22, "Colorectal": 20, "Lymphoma": 15, "Prostate": 13})
        regimen = g.r.choice(REGIMENS[site])
        chair = g.ts()
        arrived = chair + g.mins(35, 0.6)
        yield {"infusion_visit_id": f"INF{i:06d}", "patient_id": pid, "primary_cancer_site": site,
               "regimen_name": regimen, "chair_ready_ts": chair, "drug_arrived_ts": arrived,
               "infusion_start_ts": arrived + g.mins(10, 0.5),
               "regimen_drug_cost": g.money(9000 if regimen in ("Pembrolizumab", "TCHP") else 1800)}


def joint_replacement_episodes(g: Gen):
    for i in range(1, g.n(500) + 1):
        admit = g.ts().replace(hour=6, minute=g.r.randrange(60))
        surgery = admit + g.mins(90, 0.3)
        incision = surgery + g.mins(30, 0.3)
        closure = incision + g.mins(95, 0.25)
        preop = g.r.randint(25, 55)
        yield {"surgical_case_id": f"JR{i:06d}", "joint_type": g.pick({"Knee": 55, "Hip": 38, "Shoulder": 7}),
               "admit_ts": admit, "surgery_ts": surgery, "incision_ts": incision, "closure_ts": closure,
               "discharge_ts": closure + timedelta(days=g.r.choice([1, 1, 2, 2, 3, 4])),
               "had_ssi": g.chance(0.012), "koos_preop": preop,
               "koos_90d": None if g.chance(0.15) else min(100, preop + int(g.r.gauss(30, 12)))}


def outpatient_visits(g: Gen):
    specialties = {"Cardiology": 15, "Dermatology": 12, "Endocrinology": 10, "Gastroenterology": 10,
                   "Neurology": 9, "Orthopedics": 16, "Pulmonology": 8, "Rheumatology": 6, "Urology": 14}
    for i in range(1, g.n(3000) + 1):
        pid, _, _ = g.patient()
        check_in = g.ts()
        yield {"encounter_id": f"OP{i:07d}", "patient_id": pid, "clinic_specialty": g.pick(specialties),
               "check_in_ts": check_in, "roomed_ts": check_in + g.mins(14, 0.6)}


def pcp_appointments(g: Gen):
    clinics = ["Elm Street Family Medicine", "Lakeside Primary Care", "Northgate Internal Medicine",
               "Riverside Pediatrics"]
    for i in range(1, g.n(3500) + 1):
        member, age, _ = g.patient()
        status = g.pick({"COMPLETED": 80, "CANCELLED": 12, "NO_SHOW": 8})
        clinic = "Riverside Pediatrics" if age < 18 else g.r.choice(clinics[:3])
        yield {"appointment_id": f"AP{i:07d}", "member_id": member, "age_years": age, "clinic_name": clinic,
               "appointment_ts": g.ts().replace(minute=g.r.choice([0, 15, 30, 45]), second=0),
               "appointment_status": status, "is_no_show": status == "NO_SHOW",
               "lead_time_days": int(g.r.lognormvariate(math.log(12), 0.8))}


def surgical_cases(g: Gen):
    """Cases scheduled back to back per OR room per day, so turnover time is real."""
    rooms = [f"OR-{k:02d}" for k in range(1, 9)]
    categories = {"General": 25, "Orthopedic": 22, "Cardiac": 8, "Gynecologic": 12, "Urologic": 10,
                  "Neurosurgery": 6, "ENT": 9, "Vascular": 8}
    n_days = max(1, int(150 * g.scale))
    i = 0
    for d in range(n_days):
        day = END - timedelta(days=n_days - d)
        if day.weekday() >= 5:
            continue
        for room in rooms:
            scheduled = day.replace(hour=7, minute=30)
            prev_out = None
            for _ in range(g.r.randint(2, 5)):
                i += 1
                if g.chance(0.72):  # on time: within 5 minutes of the scheduled start
                    in_room = scheduled + timedelta(minutes=g.r.uniform(-5, 5))
                else:
                    in_room = scheduled + timedelta(minutes=5) + g.mins(18, 0.7)
                if prev_out is not None:  # room turnover takes at least 15 minutes
                    in_room = max(in_room, prev_out + timedelta(minutes=15))
                incision = in_room + g.mins(28, 0.3)
                closure = incision + g.mins(85, 0.6)
                out_room = closure + g.mins(10, 0.3)
                pacu_out = out_room + g.mins(75, 0.4)
                yield {"surgical_case_id": f"SC{i:06d}", "or_room_id": room, "cpt_category": g.pick(categories),
                       "scheduled_start_ts": scheduled, "prev_out_room_ts": prev_out, "in_room_ts": in_room,
                       "incision_ts": incision, "closure_ts": closure, "pacu_in_ts": out_room + g.mins(3, 0.3),
                       "pacu_out_ts": pacu_out, "started_on_time": in_room <= scheduled + timedelta(minutes=5),
                       "had_ssi": g.chance(0.02)}
                prev_out = out_room
                scheduled = out_room + timedelta(minutes=45)  # next slot, on a quarter hour
                scheduled = scheduled.replace(minute=(scheduled.minute // 15) * 15, second=0, microsecond=0)


def anesthesia_records(g: Gen):
    for i, c in enumerate(g.tables["clinical.surgical_cases"], 1):
        start = c["in_room_ts"] + g.mins(4, 0.4)
        yield {"anesthesia_case_id": f"AN{i:06d}", "surgical_case_id": c["surgical_case_id"],
               "asa_physical_status": int(g.pick({"1": 10, "2": 45, "3": 35, "4": 9, "5": 1})),
               "anesthesia_type": g.pick({"General": 68, "MAC": 14, "Regional": 10, "Neuraxial": 8}),
               "anesthesia_start_ts": start, "induction_complete_ts": start + g.mins(14, 0.4),
               "started_on_time": c["started_on_time"], "had_ponv": g.chance(0.18)}


def surgical_episode_facts(g: Gen):
    ponv = {a["surgical_case_id"]: a["had_ponv"] for a in g.tables["diagnostics.anesthesia_records"]}
    for i, c in enumerate(g.tables["clinical.surgical_cases"], 1):
        yield {"surgical_case_id": c["surgical_case_id"], "encounter_id": f"SE{i:07d}",
               "cpt_category": c["cpt_category"], "surgeon_npi": f"{1003000000 + 7919 * g.r.randrange(40)}",  # pool of 40 surgeons
               "incision_ts": c["incision_ts"], "closure_ts": c["closure_ts"], "had_ssi": c["had_ssi"],
               "had_ponv": ponv[c["surgical_case_id"]],
               "direct_cost_amt": g.money(48000 if c["cpt_category"] == "Cardiac" else 14000, 0.5),
               "periop_drug_cost_amt": g.money(900, 0.7)}


def lab_orders(g: Gen):
    panels = {"Basic metabolic panel": 25, "Complete blood count": 25, "Troponin I": 10, "Lipid panel": 8,
              "Hepatic function panel": 8, "Coagulation panel": 8, "Urinalysis": 10, "Blood culture": 6}
    for i in range(1, g.n(6000) + 1):
        priority = g.pick({"STAT": 30, "ROUTINE": 60, "TIMED": 10})
        ordered = g.ts()
        rejected = g.chance(0.025)
        yield {"lab_order_id": f"L{i:08d}", "loinc_panel": g.pick(panels), "order_priority": priority,
               "ordered_ts": ordered, "resulted_ts": None if rejected else ordered + g.mins(45 if priority == "STAT" else 180, 0.6),
               "result_flag": None if rejected else g.pick({"NORMAL": 70, "ABNORMAL": 26, "CRITICAL": 4}),
               "specimen_rejected": rejected}


def imaging_studies(g: Gen):
    for i in range(1, g.n(2500) + 1):
        modality = g.pick({"XR": 45, "CT": 25, "US": 15, "MR": 12, "NM": 3})
        done = g.ts()
        yield {"accession_number": f"ACC{i:08d}", "modality_code": modality, "exam_complete_ts": done,
               "report_signed_ts": None if g.chance(0.01) else done + g.mins(40 if modality in ("XR", "CT") else 120, 0.8),
               "is_repeat": g.chance(0.03)}


def medication_orders(g: Gen):
    classes = {"Antibiotics": (25, 18.0), "Analgesics": (25, 4.5), "Anticoagulants": (12, 32.0),
               "Antiemetics": (12, 3.0), "Insulins": (10, 45.0), "Biologics": (3, 2400.0),
               "Cardiovascular": (13, 6.0)}
    for i in range(1, g.n(5000) + 1):
        cls = g.r.choices(list(classes), weights=[w for w, _ in classes.values()])[0]
        order = g.ts()
        qty = round(g.r.choice([1, 1, 1, 2, 2, 4]) * g.r.choice([0.5, 1, 1, 1, 2]), 2)
        yield {"medication_order_id": f"MO{i:08d}", "therapeutic_class": cls, "order_ts": order,
               "dispensed_ts": order + g.mins(35, 0.7), "dose_qty": qty,
               "acquisition_cost": round(qty * g.money(classes[cls][1], 0.4), 2),
               "is_override_pull": g.chance(0.06)}


def rehab_stays(g: Gen):
    for i in range(1, g.n(400) + 1):
        pid, age, _ = g.patient()
        admit = g.ts()
        fim_in = g.r.randint(30, 90)
        days = g.r.randint(7, 21)
        yield {"rehab_stay_id": f"RH{i:06d}", "patient_id": pid, "age_years": max(age, 18),
               "impairment_group": g.pick({"Stroke": 22, "Brain injury": 10, "Spinal cord injury": 6,
                                           "Orthopedic": 30, "Debility": 20, "Cardiac": 12}),
               "admit_ts": admit, "discharge_ts": admit + timedelta(days=days),
               "therapy_minutes": days * g.r.randint(150, 200), "fim_admit_score": fim_in,
               "fim_discharge_score": min(126, fim_in + max(0, int(g.r.gauss(22, 9))))}


def transfusions(g: Gen):
    abo = {"O+": 37, "A+": 34, "B+": 9, "AB+": 3, "O-": 7, "A-": 6, "B-": 2, "AB-": 1}
    for i in range(1, g.n(1500) + 1):
        product = g.pick({"RBC": 60, "Platelets": 20, "Plasma": 15, "Cryoprecipitate": 5})
        yield {"transfusion_id": f"TX{i:06d}", "blood_product": product, "abo_rh": g.pick(abo),
               "units": g.r.choice([1, 1, 1, 2, 2, 3]) * (5 if product == "Cryoprecipitate" else 1),
               "issued_ts": g.ts(), "is_wasted": g.chance(0.025), "had_transfusion_reaction": g.chance(0.004)}


def encounter_facts(g: Gen):
    unit_facility = {u[0]: dict((f[0], f[1]) for f in FACILITIES)[u[3]] for u in UNITS}
    unit_line = {u[0]: u[2] for u in UNITS}
    g.service_line = {}  # encounter_id -> service line, read by encounter_financials
    i = 0
    for a in g.tables["clinical.admissions"]:
        i += 1
        yield {"encounter_id": f"EN{i:07d}", "admission_id": a["admission_id"],
               "facility_name": unit_facility[a["unit_id"]], "admit_ts": a["admit_ts"],
               "discharge_ts": a["discharge_ts"], "readmit_within_30d": a["readmit_within_30d"],
               "inpatient_fall": g.chance(0.006), "left_without_being_seen": False,
               "payer_category": a["payer_category"]}
        g.service_line[f"EN{i:07d}"] = unit_line[a["unit_id"]]
    for v in g.tables["clinical.ed_visits"]:
        if v["visit_status"] == "VOID" or v["disposition"] == "ADMIT":
            continue  # admitted ED visits are counted through their admission
        i += 1
        yield {"encounter_id": f"EN{i:07d}", "admission_id": None,
               "facility_name": FACILITIES[2][1] if v["age_years"] < 18 else g.r.choice(FACILITIES[:2])[1],
               "admit_ts": v["arrival_ts"], "discharge_ts": v["departure_ts"], "readmit_within_30d": False,
               "inpatient_fall": False, "left_without_being_seen": v["left_without_being_seen"],
               "payer_category": v["payer_category"]}
        g.service_line[f"EN{i:07d}"] = "Emergency"


def encounter_financials(g: Gen):
    for e in g.tables["enterprise.encounter_facts"]:
        inpatient = e["admission_id"] is not None
        gross = g.money(42000 if inpatient else 3200, 0.7)
        direct = round(gross * g.r.uniform(0.18, 0.32), 2)
        posted = (e["discharge_ts"] or END) + timedelta(days=g.r.randint(1, 10))
        yield {"encounter_id": e["encounter_id"], "facility_name": e["facility_name"],
               "service_line": g.service_line[e["encounter_id"]], "payer_category": e["payer_category"],
               "posting_date": min(posted, END).date(), "gross_charge_amt": gross,
               "contractual_adj_amt": round(gross * g.r.uniform(0.45, 0.7), 2), "direct_cost_amt": direct,
               "total_cost_amt": round(direct * g.r.uniform(1.25, 1.6), 2)}


def claims(g: Gen):
    fin = g.tables["finance.encounter_financials"]
    for i, f in enumerate(g.r.sample(fin, min(len(fin), g.n(3500))), 1):
        payer = f["payer_category"]
        status = g.pick({"PAID": 78, "DENIED": 10, "PENDING": 12})
        bill = f["posting_date"] + timedelta(days=g.r.randint(1, 5))
        billed = f["gross_charge_amt"]
        paid_date = bill + timedelta(days=int(g.r.lognormvariate(math.log(28), 0.5))) if status == "PAID" else None
        if paid_date and paid_date > END.date():
            paid_date, status = None, "PENDING"
        paid = round(billed * g.r.uniform(0.3 if payer in ("Medicare", "Medicaid") else 0.45, 0.65), 2) if paid_date else 0.0
        yield {"claim_id": f"CL{i:07d}", "encounter_id": f["encounter_id"], "claim_payer_category": payer,
               "claim_status": status, "carc_code": g.pick({"CO-16": 30, "CO-50": 20, "CO-97": 15, "CO-197": 20,
                                                            "PR-27": 15}) if status == "DENIED" else None,
               "bill_date": bill, "paid_date": paid_date, "gross_charge_amt": f["gross_charge_amt"],
               "billed_amt": billed, "paid_amt": paid}


def unit_shift_summary(g: Gen):
    n_days = max(1, int(90 * g.scale))
    for d in range(n_days):
        day = END - timedelta(days=n_days - d)
        for uid, name, line, fid, beds in UNITS:
            for hour in (7, 19):
                census = max(1, int(beds * g.r.uniform(0.65, 0.98)))
                ratio = 2.0 if "ICU" in name else 4.0 if "Delivery" in name else 5.0
                yield {"unit_shift_id": f"{uid}-{day:%Y%m%d}-{hour:02d}", "unit_name": name,
                       "shift_start_ts": day.replace(hour=hour), "patient_days": round(census / 2, 2),
                       "nursing_hours": round(census / ratio * 12 * g.r.uniform(0.9, 1.15), 2),
                       "had_fall": g.chance(0.02), "hapi_flag": g.chance(0.01)}


def work_orders(g: Gen):
    for i in range(1, g.n(1200) + 1):
        preventive = g.chance(0.45)
        asset = g.pick({"HVAC": 25, "Electrical": 15, "Plumbing": 15, "Medical gas": 8, "Elevators": 7,
                        "Life safety": 12, "Building envelope": 8, "Biomedical equipment": 10})
        requested = g.ts()
        done = None if g.chance(0.06) else requested + g.mins(2880 if preventive else 600, 0.9)
        if done and done > END:
            done = None
        yield {"work_order_id": f"WO{i:06d}", "building_code": g.pick({"RMC-A": 30, "RMC-B": 25, "NCH": 30, "SBC": 15}),
               "asset_class": asset,
               "requested_ts": requested, "completed_ts": done, "is_preventive": preventive,
               "labor_cost": g.money(180 if preventive else 260), "parts_cost": g.money(60, 1.0) if g.chance(0.6) else 0.0}


def it_tickets(g: Gen):
    apps = {"EHR": 35, "PACS": 12, "Lab system": 10, "Pharmacy system": 8, "Email": 15, "Network": 12, "Printing": 8}
    sla_minutes = {"P1": 240, "P2": 480, "P3": 1440, "P4": 4320}
    for i in range(1, g.n(2000) + 1):
        priority = g.pick({"P1": 5, "P2": 20, "P3": 50, "P4": 25})
        opened = g.ts()
        resolved = None if g.chance(0.05) else opened + g.mins(sla_minutes[priority] * 0.45, 0.8)
        if resolved and resolved > END:
            resolved = None
        yield {"ticket_id": f"INC{i:07d}", "affected_application": g.pick(apps), "priority": priority,
               "opened_ts": opened, "resolved_ts": resolved,
               "met_sla": bool(resolved and (resolved - opened) <= timedelta(minutes=sla_minutes[priority]))}


# --- table catalog (generation order matters: later tables read earlier ones) ---------

S, I, B, T, D = "STRING", "INT", "BOOLEAN", "TIMESTAMP", "DATE"
M = "DECIMAL(12,2)"

TABLES = [
    Table("ref.facilities", "Hospitals in the system", [
        ("facility_id", S), ("facility_name", S), ("city", S)], facilities),
    Table("ref.nursing_units", "Inpatient nursing units", [
        ("unit_id", S), ("unit_name", S), ("service_line", S), ("facility_id", S), ("bed_count", I)], nursing_units),
    Table("clinical.ed_visits", "One row per emergency department visit", [
        ("visit_id", S), ("patient_id", S), ("age_years", I), ("arrival_ts", T), ("provider_seen_ts", T),
        ("admit_decision_ts", T), ("departure_ts", T), ("esi_level", I), ("disposition", S),
        ("left_without_being_seen", B), ("payer_category", S), ("visit_status", S)], ed_visits),
    Table("clinical.chest_pain_encounters", "ED chest pain pathway encounters", [
        ("encounter_id", S), ("patient_id", S), ("arrival_ts", T), ("provider_seen_ts", T),
        ("troponin_order_ts", T), ("troponin_result_ts", T), ("balloon_ts", T), ("discharge_dx_group", S)],
        chest_pain_encounters),
    Table("clinical.admissions", "Inpatient admissions", [
        ("admission_id", S), ("patient_id", S), ("age_years", I), ("gender_code", S), ("unit_id", S),
        ("admit_ts", T), ("discharge_ts", T), ("discharged_before_noon", B), ("readmit_within_30d", B),
        ("avoidable_days", I), ("discharge_disposition", S), ("payer_category", S)], admissions),
    Table("clinical.icu_stays", "ICU stays within an admission", [
        ("icu_stay_id", S), ("admission_id", S), ("icu_in_ts", T), ("icu_out_ts", T), ("on_ventilator", B),
        ("expired_in_icu", B)], icu_stays),
    Table("clinical.stroke_alerts", "Code stroke alerts", [
        ("alert_id", S), ("stroke_type", S), ("arrival_ts", T), ("alert_ts", T), ("ct_start_ts", T), ("tpa_ts", T),
        ("tpa_within_60_min", B)], stroke_alerts),
    Table("clinical.deliveries", "Births", [
        ("delivery_id", S), ("delivery_ts", T), ("delivery_method", S), ("is_cesarean", B), ("csection_decision_ts", T),
        ("incision_ts", T), ("birth_weight_g", I), ("newborn_to_nicu", B)], deliveries),
    Table("clinical.infusion_visits", "Oncology infusion chair visits", [
        ("infusion_visit_id", S), ("patient_id", S), ("primary_cancer_site", S), ("regimen_name", S),
        ("chair_ready_ts", T), ("drug_arrived_ts", T), ("infusion_start_ts", T), ("regimen_drug_cost", M)],
        infusion_visits),
    Table("clinical.joint_replacement_episodes", "Hip, knee and shoulder replacement episodes", [
        ("surgical_case_id", S), ("joint_type", S), ("admit_ts", T), ("surgery_ts", T), ("incision_ts", T),
        ("closure_ts", T), ("discharge_ts", T), ("had_ssi", B), ("koos_preop", I), ("koos_90d", I)],
        joint_replacement_episodes),
    Table("clinical.outpatient_visits", "Specialty clinic visits", [
        ("encounter_id", S), ("patient_id", S), ("clinic_specialty", S), ("check_in_ts", T), ("roomed_ts", T)],
        outpatient_visits),
    Table("clinical.pcp_appointments", "Primary care appointments", [
        ("appointment_id", S), ("member_id", S), ("age_years", I), ("clinic_name", S), ("appointment_ts", T),
        ("appointment_status", S), ("is_no_show", B), ("lead_time_days", I)], pcp_appointments),
    Table("clinical.surgical_cases", "Operating room cases", [
        ("surgical_case_id", S), ("or_room_id", S), ("cpt_category", S), ("scheduled_start_ts", T),
        ("prev_out_room_ts", T), ("in_room_ts", T), ("incision_ts", T), ("closure_ts", T), ("pacu_in_ts", T),
        ("pacu_out_ts", T), ("started_on_time", B), ("had_ssi", B)], surgical_cases),
    Table("diagnostics.anesthesia_records", "Anesthesia records, one per surgical case", [
        ("anesthesia_case_id", S), ("surgical_case_id", S), ("asa_physical_status", I), ("anesthesia_type", S),
        ("anesthesia_start_ts", T), ("induction_complete_ts", T), ("started_on_time", B), ("had_ponv", B)],
        anesthesia_records),
    Table("enterprise.surgical_episode_facts", "Surgical episodes with cost", [
        ("surgical_case_id", S), ("encounter_id", S), ("cpt_category", S), ("surgeon_npi", S),
        ("incision_ts", T), ("closure_ts", T), ("had_ssi", B), ("had_ponv", B), ("direct_cost_amt", M),
        ("periop_drug_cost_amt", M)], surgical_episode_facts),
    Table("diagnostics.lab_orders", "Laboratory orders", [
        ("lab_order_id", S), ("loinc_panel", S), ("order_priority", S), ("ordered_ts", T), ("resulted_ts", T),
        ("result_flag", S), ("specimen_rejected", B)], lab_orders),
    Table("diagnostics.imaging_studies", "Radiology exams", [
        ("accession_number", S), ("modality_code", S), ("exam_complete_ts", T), ("report_signed_ts", T),
        ("is_repeat", B)], imaging_studies),
    Table("diagnostics.medication_orders", "Pharmacy medication orders", [
        ("medication_order_id", S), ("therapeutic_class", S), ("order_ts", T), ("dispensed_ts", T),
        ("dose_qty", "DECIMAL(10,2)"), ("acquisition_cost", M), ("is_override_pull", B)], medication_orders),
    Table("diagnostics.rehab_stays", "Inpatient rehabilitation stays", [
        ("rehab_stay_id", S), ("patient_id", S), ("age_years", I), ("impairment_group", S), ("admit_ts", T),
        ("discharge_ts", T), ("therapy_minutes", I), ("fim_admit_score", I), ("fim_discharge_score", I)], rehab_stays),
    Table("diagnostics.transfusions", "Blood product transfusions", [
        ("transfusion_id", S), ("blood_product", S), ("abo_rh", S), ("units", I), ("issued_ts", T),
        ("is_wasted", B), ("had_transfusion_reaction", B)], transfusions),
    Table("enterprise.encounter_facts", "Inpatient and ED encounters across facilities", [
        ("encounter_id", S), ("admission_id", S), ("facility_name", S), ("admit_ts", T), ("discharge_ts", T),
        ("readmit_within_30d", B), ("inpatient_fall", B), ("left_without_being_seen", B), ("payer_category", S)],
        encounter_facts),
    Table("finance.encounter_financials", "Charges and costs, one row per encounter", [
        ("encounter_id", S), ("facility_name", S), ("service_line", S), ("payer_category", S), ("posting_date", D), ("gross_charge_amt", M),
        ("contractual_adj_amt", M), ("direct_cost_amt", M), ("total_cost_amt", M)], encounter_financials),
    Table("finance.claims", "Payer claims", [
        ("claim_id", S), ("encounter_id", S), ("claim_payer_category", S), ("claim_status", S), ("carc_code", S),
        ("bill_date", D), ("paid_date", D), ("gross_charge_amt", M), ("billed_amt", M), ("paid_amt", M)], claims),
    Table("nursing.unit_shift_summary", "Nursing unit staffing and quality per shift", [
        ("unit_shift_id", S), ("unit_name", S), ("shift_start_ts", T), ("patient_days", "DECIMAL(8,2)"),
        ("nursing_hours", "DECIMAL(8,2)"), ("had_fall", B), ("hapi_flag", B)], unit_shift_summary),
    Table("ops.work_orders", "Facilities work orders", [
        ("work_order_id", S), ("building_code", S), ("asset_class", S), ("requested_ts", T), ("completed_ts", T),
        ("is_preventive", B), ("labor_cost", M), ("parts_cost", M)], work_orders),
    Table("ops.it_tickets", "IT service desk tickets", [
        ("ticket_id", S), ("affected_application", S), ("priority", S), ("opened_ts", T), ("resolved_ts", T),
        ("met_sla", B)], it_tickets),
]


def build(seed: int = 42, scale: float = 1.0) -> List[Table]:
    """Generate every table's rows. Raises if a generator's columns don't match its DDL."""
    g = Gen(seed, scale)
    for t in TABLES:
        t.rows = list(t.generate(g))
        cols = [c for c, _ in t.columns]
        for row in t.rows[:1] + t.rows[-1:]:
            if list(row) != cols:
                raise AssertionError(f"{t.name}: generator yields {list(row)}, DDL has {cols}")
        g.tables[t.name] = t.rows
    return TABLES


# --- SQL rendering ---------------------------------------------------------------------


def ident(*parts: str) -> str:
    return ".".join("`" + p.replace("`", "``") + "`" for p in parts)


def literal(value: object, sql_type: str) -> str:
    if value is None:
        return "NULL"
    if sql_type == "BOOLEAN":
        return "true" if value else "false"
    if sql_type == "TIMESTAMP":
        return f"TIMESTAMP'{value:%Y-%m-%d %H:%M:%S}'"
    if sql_type == "DATE":
        return f"DATE'{value:%Y-%m-%d}'"
    if sql_type.startswith("DECIMAL"):
        scale = int(sql_type.rstrip(")").split(",")[1])
        return f"{value:.{scale}f}"
    if sql_type == "INT":
        return str(int(value))
    # Spark SQL string literal: backslash escapes; '' is not an escape there.
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def _target(t: Table, single_schema: Optional[str]) -> Tuple[str, str]:
    schema, name = t.name.split(".")
    return (single_schema or schema), name


def ddl_statements(tables: List[Table], catalog: str, single_schema: Optional[str] = None) -> List[str]:
    """Schemas + tables. With single_schema, every table goes there and no schema is created."""
    out = [] if single_schema else [
        f"CREATE SCHEMA IF NOT EXISTS {ident(catalog, s)}" for s in sorted({t.schema for t in tables})]
    for t in tables:
        schema, name = _target(t, single_schema)
        cols = ",\n".join(f"  {ident(c)} {typ}" for c, typ in t.columns)
        out.append(f"CREATE OR REPLACE TABLE {ident(catalog, schema, name)} (\n{cols}\n)\n"
                   f"COMMENT {literal(t.comment, 'STRING')}")
    return out


def insert_statements(tables: List[Table], catalog: str, batch: int = BATCH_ROWS,
                      single_schema: Optional[str] = None) -> List[str]:
    out = []
    for t in tables:
        schema, name = _target(t, single_schema)
        head = f"INSERT INTO {ident(catalog, schema, name)} ({', '.join(ident(c) for c, _ in t.columns)}) VALUES\n"
        for k in range(0, len(t.rows), batch):
            rows = ",\n".join("  (" + ", ".join(literal(r[c], typ) for c, typ in t.columns) + ")"
                              for r in t.rows[k:k + batch])
            out.append(head + rows)
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="synthetic_data", description=__doc__.split("\n\n")[0])
    ap.add_argument("--catalog", required=True, help="catalog for all tables (must already exist)")
    ap.add_argument("--schema", help="put every table in this one existing schema instead of creating "
                    "clinical, finance, ... (table names don't collide)")
    ap.add_argument("--out", type=Path, default=Path("build/testdata"), help="folder for ddl.sql and data.sql")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--scale", type=float, default=1.0, help="row-count multiplier (default 1 = ~60k rows)")
    ap.add_argument("--load", action="store_true", help="also run the SQL on a SQL warehouse")
    ap.add_argument("--warehouse-id", default=os.environ.get("DATABRICKS_WAREHOUSE_ID"))
    ap.add_argument("--profile", help="profile in ~/.databrickscfg")
    ap.add_argument("-q", "--quiet", action="store_true")
    args = ap.parse_args(argv)
    say = (lambda *a: None) if args.quiet else print

    tables = build(args.seed, args.scale)
    ddl = ddl_statements(tables, args.catalog, args.schema)
    inserts = insert_statements(tables, args.catalog, single_schema=args.schema)
    args.out.mkdir(parents=True, exist_ok=True)
    header = f"-- Generated by scripts/synthetic_data.py (seed {args.seed}, scale {args.scale}).\n"
    (args.out / "ddl.sql").write_text(header + "".join(s + ";\n\n" for s in ddl), encoding="utf-8")
    (args.out / "data.sql").write_text(header + "".join(s + ";\n\n" for s in inserts), encoding="utf-8")
    for t in tables:
        say(f"{len(t.rows):>7,} rows  {args.catalog}.{'.'.join(_target(t, args.schema))}")
    say(f"wrote {args.out / 'ddl.sql'} and {args.out / 'data.sql'} "
        f"({sum(len(t.rows) for t in tables):,} rows, {len(inserts)} INSERT statements)")

    if not args.load:
        return 0
    if not args.warehouse_id:
        print("synthetic_data: --warehouse-id or $DATABRICKS_WAREHOUSE_ID is required with --load", file=sys.stderr)
        return 2
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from deploy_metric_views import make_client, run_sql

    client = make_client(args.profile)
    statements = ddl + inserts
    for k, sql in enumerate(statements, 1):
        try:
            run_sql(client, args.warehouse_id, sql)
        except Exception as e:  # noqa: BLE001
            print(f"error: statement {k}/{len(statements)} failed: {e}\n{sql[:300]}", file=sys.stderr)
            return 1
        if k == len(ddl) or k % 20 == 0 or k == len(statements):
            say(f"loaded {k}/{len(statements)} statements")
    say(f"synthetic_data: {len(tables)} tables loaded into catalog {args.catalog}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
