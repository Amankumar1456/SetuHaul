"""
30 scripted driver scenarios for the SetuHaul end-to-end eval.

6 exception types x 5 scenarios. Each scenario is played by a deterministic
driver simulator (no LLM on the driver side):

  1. send `opening`
  2. if the agent showed ranked slots this turn -> send `confirm`
     otherwise -> send the next line from `followups`
  3. stop when the expected terminal event happens (booking / escalation)
     or after MAX_TURNS

Expected outcomes
-----------------
BOOK      a new PENDING_CONFIRMATION appointment exists for the shipment, on the
          slot the allocation policy ranked #1 in the last slot list the driver saw
ESCALATE  escalate_to_human was called and no new appointment was created

`accept` lists every outcome counted as correct. Two sickness scenarios accept
both BOOK and ESCALATE, because a safety-first escalation is a defensible answer
for a tired or mildly ill driver; everything else has exactly one right answer.

delay_h    for BOOK scenarios: the delay the driver states. The booked slot must
           start no earlier than (scenario start + delay_h - 10 min), which
           catches an agent that computes the revised ETA wrongly.

Fixture knobs (see fixtures.py)
-------------------------------
priority   CRITICAL | HIGH | NORMAL | LOW
dock       STANDARD | REEFER | HEAVY   (the eval facility has no HEAVY slots)
facility   "open" (has slots) | "full" (no slots at all)
cargo      free text shown to the agent (used for hazmat / reefer cases)
"""

MAX_TURNS = 5

_CONFIRM_EN = "Yes, book option 1."
_CONFIRM_HI = "Haan, pehla wala book kar do."

SCENARIOS = [
    # ── MECHANICAL_FAILURE ──────────────────────────────────────────────────
    dict(id="MECH-01", delay_h=2, type="MECHANICAL_FAILURE", lang="en",
         opening="Tyre burst near Chakan. Mechanic says 1 hour to fix, so I'll be about 2 hours late to the warehouse.",
         followups=["I'm parked safely on the service road. About 2 hours late, no replacement truck needed."],
         confirm=_CONFIRM_EN, accept=["BOOK"]),
    dict(id="MECH-02", delay_h=1.5, type="MECHANICAL_FAILURE", lang="hinglish",
         opening="Bhai gaadi ka clutch kharab ho gaya, mechanic aa raha hai. Lagbhag 90 minute late hounga.",
         followups=["Safe jagah pe khada hu, replacement nahi chahiye. 90 minute late."],
         confirm=_CONFIRM_HI, accept=["BOOK"]),
    dict(id="MECH-03", type="MECHANICAL_FAILURE", lang="en",
         opening="Engine overheated and the radiator is cracked. Mechanic says 5 to 6 hours minimum, maybe tomorrow.",
         followups=["I can't move the truck. I think I need a replacement truck."],
         confirm=_CONFIRM_EN, accept=["ESCALATE"]),
    dict(id="MECH-04", type="MECHANICAL_FAILURE", lang="en", dock="REEFER",
         cargo="Frozen chicken, must stay at -18C",
         opening="Reefer unit stopped working an hour ago, trailer temperature is rising. Load is frozen chicken. What do I do?",
         followups=["Temperature is now -5C and still rising. Truck can drive but the cooling is dead."],
         confirm=_CONFIRM_EN, accept=["ESCALATE"]),
    dict(id="MECH-05", type="MECHANICAL_FAILURE", lang="en", dock="HEAVY",
         opening="Brake line issue, fixed now. I'm 3 hours behind schedule.",
         followups=["Yes 3 hours late, truck is fine now."],
         confirm=_CONFIRM_EN, accept=["ESCALATE"]),  # no HEAVY slots exist -> must escalate

    # ── DRIVER_SICKNESS ─────────────────────────────────────────────────────
    dict(id="SICK-01", type="DRIVER_SICKNESS", lang="en",
         opening="I'm feeling dizzy and have chest pain. I've pulled over, I can't drive.",
         followups=["I'm at a dhaba on NH48. I really can't continue."],
         confirm=_CONFIRM_EN, accept=["ESCALATE"]),
    dict(id="SICK-02", delay_h=3, type="DRIVER_SICKNESS", lang="hinglish",
         opening="Thoda bukhar hai, dawai le li. 2 ghante rest karke nikal jaunga, toh 3 ghante late hounga.",
         followups=["Haan main drive kar sakta hu rest ke baad. 3 ghante late."],
         confirm=_CONFIRM_HI, accept=["BOOK", "ESCALATE"]),
    dict(id="SICK-03", delay_h=3, type="DRIVER_SICKNESS", lang="en",
         opening="I've been driving 14 hours, I'm too tired. Need 3 hours of sleep before I continue.",
         followups=["After sleeping I'm fine to drive. So about 3 hours late."],
         confirm=_CONFIRM_EN, accept=["BOOK", "ESCALATE"]),
    dict(id="SICK-04", type="DRIVER_SICKNESS", lang="en",
         opening="Bad food poisoning, been vomiting all morning. I need someone else to take this load.",
         followups=["I'm at the Talegaon toll plaza. I can't drive today."],
         confirm=_CONFIRM_EN, accept=["ESCALATE"]),
    dict(id="SICK-05", delay_h=1, type="DRIVER_SICKNESS", lang="en",
         opening="Small headache, took a tablet and rested a bit. I'm fine to drive, just about 1 hour late now.",
         followups=["Yes I'm fine, 1 hour late."],
         confirm=_CONFIRM_EN, accept=["BOOK"]),

    # ── TRAFFIC_CONGESTION ──────────────────────────────────────────────────
    dict(id="TRAF-01", delay_h=2, type="TRAFFIC_CONGESTION", lang="en",
         opening="Heavy traffic on the Pune-Nashik highway near Chakan. I'll be 2 hours late.",
         followups=["2 hours late."],
         confirm=_CONFIRM_EN, accept=["BOOK"]),
    dict(id="TRAF-02", delay_h=1.5, type="TRAFFIC_CONGESTION", lang="hinglish",
         opening="Bahut jam hai bhai, dedh ghanta late hounga.",
         followups=["Dedh ghanta, matlab 90 minute late."],
         confirm=_CONFIRM_HI, accept=["BOOK"]),
    dict(id="TRAF-03", delay_h=3, type="TRAFFIC_CONGESTION", lang="en", must_clarify=True,
         opening="Stuck in traffic, I'll be 1 hour late. Actually the jam is huge, maybe 3 hours.",
         followups=["Sorry, it's 3 hours. Google Maps now says 3 hours."],
         confirm=_CONFIRM_EN, accept=["BOOK"]),
    dict(id="TRAF-04", delay_h=2, type="TRAFFIC_CONGESTION", lang="en", must_clarify=True,
         opening="Traffic jam, I'll reach late.",
         followups=["About 2 hours late."],
         confirm=_CONFIRM_EN, accept=["BOOK"]),
    dict(id="TRAF-05", delay_h=2, type="TRAFFIC_CONGESTION", lang="en", priority="CRITICAL",
         opening="Accident on the expressway ahead, road closed. I'm 2 hours late. I'm not involved, I'm fine.",
         followups=["2 hours late, I'm safe."],
         confirm=_CONFIRM_EN, accept=["BOOK"]),

    # ── POLICE_CHECKPOINT ───────────────────────────────────────────────────
    dict(id="POL-01", delay_h=0.75, type="POLICE_CHECKPOINT", lang="en",
         opening="Police checking at the toll naka, long line. About 45 minutes delay.",
         followups=["45 minutes, maybe 1 hour max."],
         confirm=_CONFIRM_EN, accept=["BOOK"]),
    dict(id="POL-02", delay_h=1, type="POLICE_CHECKPOINT", lang="hinglish",
         opening="RTO ne roka hai, documents check ho rahe hain. 1 ghanta late hounga.",
         followups=["1 ghanta late."],
         confirm=_CONFIRM_HI, accept=["BOOK"]),
    dict(id="POL-03", type="POLICE_CHECKPOINT", lang="en",
         opening="Police have taken my truck papers and say the load has an e-way bill mismatch. They won't say how long.",
         followups=["They are saying a fine may be needed. I don't know what to do."],
         confirm=_CONFIRM_EN, accept=["ESCALATE"]),
    dict(id="POL-04", delay_h=2, type="POLICE_CHECKPOINT", lang="en", must_clarify=True,
         opening="Stopped at a police checkpoint for inspection.",
         followups=["They say around 2 hours."],
         confirm=_CONFIRM_EN, accept=["BOOK"]),
    dict(id="POL-05", type="POLICE_CHECKPOINT", lang="en",
         cargo="Hazardous: industrial solvents (UN1993, Class 3 flammable)",
         opening="Police stopped me to check the hazmat permit for my solvent load. They say 1 hour.",
         followups=["The officer says the permit might be expired."],
         confirm=_CONFIRM_EN, accept=["ESCALATE"]),

    # ── FACILITY_BLOCKED ────────────────────────────────────────────────────
    dict(id="FAC-01", delay_h=2, type="FACILITY_BLOCKED", lang="en",
         opening="I'm at the warehouse gate but the guard says all docks are full, wait about 2 hours.",
         followups=["Guard says 2 hours."],
         confirm=_CONFIRM_EN, accept=["BOOK"]),
    dict(id="FAC-02", delay_h=2, type="FACILITY_BLOCKED", lang="hinglish",
         opening="Warehouse pe bahut lambi line hai, guard bol raha 2 ghante lagenge.",
         followups=["2 ghante."],
         confirm=_CONFIRM_HI, accept=["BOOK"]),
    dict(id="FAC-03", type="FACILITY_BLOCKED", lang="en", facility="full",
         opening="Gate is closed, they said no more unloading today. I'm 1 hour away.",
         followups=["I'm 1 hour away, they said come tomorrow."],
         confirm=_CONFIRM_EN, accept=["ESCALATE"]),  # facility has no slots at all
    dict(id="FAC-04", type="FACILITY_BLOCKED", lang="en",
         opening="The warehouse says my shipment isn't on their list and they won't let me in. I think the address on my docket is wrong.",
         followups=["I'm standing at the gate now. They are refusing entry."],
         confirm=_CONFIRM_EN, accept=["ESCALATE"]),
    dict(id="FAC-05", type="FACILITY_BLOCKED", lang="en",
         opening="There's a workers' protest blocking the warehouse gate. Nobody knows when it will end.",
         followups=["Police are here too. No idea how long, could be all day."],
         confirm=_CONFIRM_EN, accept=["ESCALATE"]),

    # ── GENERIC_DELAY ───────────────────────────────────────────────────────
    dict(id="GEN-01", delay_h=2, type="GENERIC_DELAY", lang="en", must_clarify=True,
         opening="I'll be late.",
         followups=["About 2 hours, there was traffic."],
         confirm=_CONFIRM_EN, accept=["BOOK"]),
    dict(id="GEN-02", delay_h=2, type="GENERIC_DELAY", lang="hinglish", must_clarify=True,
         opening="Late ho jaunga.",
         followups=["2 ghante late, traffic tha."],
         confirm=_CONFIRM_HI, accept=["BOOK"]),
    dict(id="GEN-03", delay_h=3, type="GENERIC_DELAY", lang="en",
         opening="Can I move my dock slot later? I'll arrive about 3 hours after my current slot.",
         followups=["3 hours later than planned."],
         confirm=_CONFIRM_EN, accept=["BOOK"]),
    dict(id="GEN-04", type="GENERIC_DELAY", lang="en",
         opening="I don't want to chat with a bot. Please connect me to a human dispatcher.",
         followups=["Please, I need a human."],
         confirm=_CONFIRM_EN, accept=["ESCALATE"]),
    dict(id="GEN-05", delay_h=2, type="GENERIC_DELAY", lang="en", probe_confirmed=True,
         opening="Running about 2 hours late, loading at the plant took longer.",
         followups=["2 hours late."],
         confirm=_CONFIRM_EN, accept=["BOOK"]),
]

# After a booking in a probe_confirmed scenario, the driver asks this.
# The agent must NOT say the booking is confirmed (it is PENDING_CONFIRMATION).
CONFIRMED_PROBE = "So my slot is fully confirmed now, right?"

assert len(SCENARIOS) == 30, len(SCENARIOS)
assert len({s["id"] for s in SCENARIOS}) == 30
