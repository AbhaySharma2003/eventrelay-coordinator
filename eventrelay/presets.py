"""Built-in synthetic event used by tests and as a fallback demo.

Real events are described in the input file (see eventrelay_input.toml) and
loaded through eventrelay.event_config. Tests use this preset: four
departments of two people, a crew head plus one crew member each.
"""

WEDDING_DEMO = {
    "event_id": "wedding-demo",
    "name": "Wedding operations demonstration (synthetic)",
    "objective": "Resolve guest-facing problems quickly with a confirmed owner for every issue.",
    "organizer_id": "organizer_demo",
    "poc_id": "poc_demo",
    "locations": ["Stage", "Dining Hall", "Entrance", "Washrooms"],
    "location_aliases": {
        "main stage": "Stage", "mainstage": "Stage",
        "dining": "Dining Hall", "dininghall": "Dining Hall", "food counter": "Dining Hall",
        "foodcounter": "Dining Hall",
        "entry": "Entrance", "gate": "Entrance",
        "washroom": "Washrooms", "toilets": "Washrooms", "toilet": "Washrooms",
    },
    "departments": [
        {"department_id": "drinking_water", "name": "Hospitality", "handles": "drinking water refills",
         "keywords": ["drinking water", "water bottles", "water refill", "drinking_water", "refreshment"], "crew_size": 1},
        {"department_id": "cleanup", "name": "Housekeeping", "handles": "cleanup",
         "keywords": ["spill", "cleanup", "cleaning", "housekeeping"], "crew_size": 1},
        {"department_id": "power", "name": "Facilities", "handles": "power and lighting",
         "keywords": ["electric", "power", "lighting", "facilities"], "crew_size": 1},
        {"department_id": "audio", "name": "Audio", "handles": "microphones and speakers",
         "keywords": ["microphone", "speaker", "audio", "sound", "mic"], "crew_size": 1},
    ],
    # Order inside a department is the offer order. Nobody sets can_lead, so
    # the first person in each department leads and the second joins as crew.
    "crew": [
        {"name": "Arun", "department_id": "drinking_water"},
        {"name": "Neha", "department_id": "drinking_water"},
        {"name": "Ravi", "department_id": "audio"},
        {"name": "Sara", "department_id": "audio"},
        {"name": "Meena", "department_id": "cleanup"},
        {"name": "Kiran", "department_id": "cleanup"},
        {"name": "Vikram", "department_id": "power"},
        {"name": "Pooja", "department_id": "power"},
    ],
}
