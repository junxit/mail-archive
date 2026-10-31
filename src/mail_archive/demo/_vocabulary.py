"""Invented names and wording for the mail generator.

Everything here was written for this project (decisions D1): the people, the organizations, the
things they write about and every sentence. Real places appear only as travel destinations. The
generator turns these into addresses and hosts under reserved names only (RFC 2606).

Templates use ``str.format`` fields. Each field names a list in ``FILLERS``, and every use of a
field draws a fresh value. Lists prefixed ``PERSONAL_`` feed the Gmail-style account, and lists
prefixed ``WORK_`` feed the plain IMAP one.

Attributes:
    OWNER_NAME: The display name of the person who owns both generated accounts.
    FIRST_NAMES: Given names, some with diacritics.
    LAST_NAMES: Family names, some with diacritics.
    OTHER_SCRIPT_NAMES: Full names in non-Latin scripts, with the ASCII local part to use.
    FILLERS: The values each template field can take.
    TOPICS: Subjects and sentences for each conversation topic and newsletter.
    PERSONAL_DOMAINS: Where personal contacts have their mail.
    TRADE_DOMAINS: The contractors' domains.
    VENDOR_DOMAINS: The work account's vendors' domains.
    COMPANIES: The organization behind each business domain, for signatures.
    PERSONAL_NEWSLETTERS: List mail for the personal account. ``WORK_NEWSLETTERS`` likewise.
    PERSONAL_NOTICES: Automated notifications. ``WORK_NOTICES`` likewise.
    INVITE_TITLES: Calendar invitation titles.
    PERSONAL_SHOPS: Senders of receipts. ``WORK_SHOPS`` sends invoices.
    RECEIPT_SUBJECTS: Subjects for receipts, with ``{shop}`` and ``{order}`` fields.
    JUNK: Spam senders and subjects, all under the .invalid TLD.
    DOCX: The MIME type of a Word document.
    XLSX: The MIME type of an Excel workbook.
    PERSONAL_FILES: Attachments that conversations carry. ``WORK_FILES`` likewise.
    GREETINGS: Openings for one recipient; ``{first}`` is that person's given name.
    GROUP_GREETINGS: Openings for several recipients.
    SIGNOFFS: Closings, followed on the next line by the sender's given name.
    TITLES: Job titles for work signatures.
"""

from typing import NamedTuple


class Topic(NamedTuple):
    """Templates for one topic.

    Attributes:
        subjects: Subject lines, or headlines for a newsletter.
        sentences: Sentences that paragraphs are built from.
    """

    subjects: tuple[str, ...]
    sentences: tuple[str, ...]


OWNER_NAME = "Robin Ashdown"

FIRST_NAMES = (
    "Ada", "Amara", "Anders", "Aoife", "Arjun", "Astrid", "Ayşe", "Beatriz", "Björn", "Bram",
    "Callum", "Chiara", "Chloé", "Dagny", "Darius", "Delphine", "Elif", "Emeka", "Esme", "Fatima",
    "Felix", "Freya", "Gideon", "Hana", "Hugo", "Ilse", "Inès", "Isak", "Jonah", "José",
    "Kalani", "Keiko", "Lars", "Leilani", "Lucía", "Mateo", "Mátyás", "Maya", "Mirela", "Ngozi",
    "Niamh", "Nils", "Noor", "Olu", "Orla", "Pablo", "Petra", "Quinn", "Rafael", "Rania",
    "Renée", "Rowan", "Saoirse", "Selin", "Søren", "Tariq", "Teodor", "Tess", "Theo", "Uma",
    "Valentina", "Wren", "Yusuf", "Zara", "Zoë",
)  # fmt: skip

LAST_NAMES = (
    "Abernethy", "Achterberg", "Amadi", "Bergström", "Blackwood", "Brennan", "Brønstad",
    "Carvalho", "Castellanos", "Drummond", "Eklund", "Esposito", "Fairweather", "Galloway",
    "Gutiérrez", "Haddad", "Halvorsen", "Ibáñez", "Iwasaki", "Jablonski", "Kaur", "Kovačević",
    "Lefèvre", "Lindqvist", "MacAllister", "Marchetti", "Moreau", "Nakashima", "Novak", "Nwosu",
    "Oduya", "Okafor", "Østergaard", "Pemberton", "Quintero", "Ramírez", "Rasmussen", "Sandoval",
    "Šimić", "Takahashi", "Thorne", "Underhill", "Varga", "Vasquez", "Whitlow", "Wójcik",
    "Yilmaz", "Zielinski",
)  # fmt: skip

OTHER_SCRIPT_NAMES = (
    ("王小明", "wang.xiaoming"),
    ("佐藤美咲", "sato.misaki"),
    ("김지우", "kim.jiwoo"),
    ("Олена Коваль", "olena.koval"),
    ("Ελένη Μαυρίδου", "eleni.mavridou"),
    ("Ngọc Trần", "ngoc.tran"),
)

FILLERS: dict[str, tuple[str, ...]] = {
    "weekday": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
    "workday": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"),
    "time": ("8:30", "9:00", "9:45", "10:15", "11:00", "12:30", "1:45", "3:00", "4:30", "6:15"),
    "month": (
        "January", "February", "March", "April", "May", "June", "July", "August", "September",
        "October", "November", "December",
    ),
    "count": ("two", "three", "four", "five", "six"),
    "number": ("12", "17", "23", "38", "41", "56", "64", "75", "92", "108"),
    "code": ("QX7K2M", "LMR4T9", "ZB82HC", "PW3N6D", "TK9A4F", "HV5E7R"),
    "cafe": (
        "Café Lumière", "the Brass Kettle", "Moonrise Bakery", "the café on Mill Street",
        "Crêperie du Port",
    ),
    "dish": (
        "brisket", "lasagna", "crème brûlée", "jalapeño cornbread", "lemon tart", "dumplings",
        "ratatouille", "paella", "pierogi", "bánh mì",
    ),
    "city": (
        "Lisbon", "Kyoto", "Zürich", "Reykjavík", "Montréal", "Kraków", "Oaxaca", "Tromsø",
        "Seville", "Hanoi",
    ),
    "town": ("Larkmoor", "Fernhill", "Brightwater", "Oldquay", "Cobbleworth"),
    "peak": ("Gorse Ridge", "Hollow Ridge", "Birchcomb Knob", "Kestrel Point"),
    "venue": ("the Old Quay Theater", "the Lantern Rooms", "Gasworks Hall"),
    "book": (
        "The Salt Road", "A Map of Small Hours", "Winter at the Gull Inn",
        "The Glassmaker's Daughter", "Seven Bridges North",
    ),
    "relative": ("Aunt Petra", "Uncle Bram", "Grandma", "Grandpa Teo", "cousin Wren"),
    "pet": ("Biscuit", "Pepper", "Juniper", "Captain"),
    "plant": ("tomatoes", "pole beans", "zucchini", "jalapeños", "sweet peas", "garlic", "kale"),
    "room": ("kitchen", "bathroom", "hallway", "guest room", "mudroom"),
    "material": ("white oak", "slate", "terrazzo", "zellige tile", "birch plywood"),
    "component": ("ingest", "billing", "search", "export", "sync", "reporting"),
    "concern": (
        "rollback", "naming", "error handling", "the data model", "rate limits", "test coverage",
    ),
    "doc": ("design doc", "spec", "runbook", "roadmap", "proposal"),
    "metric": ("latency", "error rate", "throughput", "queue depth"),
    "milestone": ("the beta", "the pilot", "general availability", "the internal demo"),
    "meeting": ("standup", "planning", "the retro", "the design review"),
    "client_thing": (
        "mockups", "launch checklist", "brand guide", "menu boards", "loyalty card designs",
        "signage drafts",
    ),
    "first": FIRST_NAMES,
}  # fmt: skip

TOPICS: dict[str, Topic] = {
    "family": Topic(
        subjects=(
            "Sunday lunch at Grandma's", "Plans for {relative}'s birthday", "{dish} on {weekday}?",
            "Photos from the weekend", "Who's picking up {relative}?", "School play on {weekday}",
            "Anniversary present ideas", "Holiday logistics", "Recipe: {dish}",
            "Visiting {town} next month",
        ),
        sentences=(
            "Grandma wants everyone at the house by {time} on {weekday}.",
            "I'm making {dish} again, so bring an appetite.",
            "Can someone pick up {relative} from the station?",
            "The kids keep asking whether {pet} can come along.",
            "Dad found the old photo albums in the attic and wants to scan them.",
            "Let's keep the birthday plans quiet until the day.",
            "I booked a table at {cafe} for {time}.",
            "Mom says her {dish} recipe needs another hour in the oven, not less.",
            "The car seat is in the trunk if you need it this weekend.",
            "{relative} is driving up from {town} on {weekday}.",
            "We could do lunch at noon so the little ones can nap afterward.",
            "I'll bring the folding chairs and the big salad bowl.",
            "Please send me the photos from last weekend when you get a chance.",
            "The school play is on {weekday} at {time}, and the front row fills up fast.",
            "Remind me to return {relative}'s casserole dish.",
            "I think we should split the cost of the anniversary present {count} ways.",
        ),
    ),
    "friends": Topic(
        subjects=(
            "Hike to {peak} on {weekday}?", "Did you finish {book}?", "Tickets for {venue}",
            "Coffee this week?", "Trivia night", "Help with the move", "Catching up",
            "Dinner at {cafe}?", "Spare ticket for {weekday}", "Long time no see",
        ),
        sentences=(
            "Are you still up for the hike to {peak} on {weekday}?",
            "I finished {book} last night, and you were right about the ending.",
            "The show at {venue} starts at {time}, and doors open an hour earlier.",
            "Coffee at {cafe} before work?",
            "I owe you for the tickets, what was it again?",
            "We could try the new place on Mill Street; apparently the {dish} is excellent.",
            "Sorry I went quiet, this week ran away from me.",
            "Bring a jacket, the forecast says rain after {time}.",
            "I've got a spare ticket for {weekday} if you know anyone.",
            "Trivia night is back at the Lantern Rooms, same team as last time?",
            "Tell me how the interview went!",
            "I'm around all weekend if you want help with the move.",
            "The café has a new exhibit of naïve paintings on the walls, worth a look.",
            "Let's pick a date before the summer fills up.",
            "I still have your umbrella from last time.",
        ),
    ),
    "travel": Topic(
        subjects=(
            "Trip to {city}", "{city} itinerary, draft {count}", "Booking reference {code}",
            "Train times to {city}", "Packing list", "Ideas for {city}",
            "Ferry or the scenic route?", "Hotel options in {city}",
        ),
        sentences=(
            "The train to {city} leaves at {time}, so let's meet at the station early.",
            "I found a guesthouse near the old town with a rooftop terrace.",
            "Our booking reference is {code}; I saved it to the shared notes.",
            "Remember the plug adapters, the outlets there are different.",
            "The museum is closed on Mondays, so I moved it to {weekday}.",
            "Do we want the early ferry or the scenic route?",
            "I'd love one slow morning with a long breakfast and nowhere to be.",
            "The forecast for {city} looks mild, but pack layers anyway.",
            "I can do the driving on the first day if you take the second.",
            "There's a night market a short walk from the hotel.",
            "Check-in opens {count} hours before departure.",
            "Let's keep a running list of places people recommended.",
            "The rental car comes with a full tank, and we return it the same way.",
            "I changed some money already, but cards work almost everywhere.",
        ),
    ),
    "garden": Topic(
        subjects=(
            "Watering plot {number}", "Seed swap on {weekday}", "Too many {plant}",
            "The new compost bin", "Garden committee notes", "Frost warning tonight",
            "The slug situation", "Trimming the hedge",
        ),
        sentences=(
            "The {plant} finally came up after that warm week.",
            "I've started a second compost bin by the shed.",
            "The seed swap is on {weekday} morning at the community garden gate.",
            "Slugs got half the lettuce again, so I'm trying copper tape.",
            "Can you water plot {number} while I'm away?",
            "The jalapeños turned red overnight, more than we can eat.",
            "I'm saving seeds from the best {plant} this year.",
            "The rain barrel is full after all that rain.",
            "We should trim the hedge before the birds start nesting.",
            "Anyone want spare seedlings? I planted far too many {plant}.",
            "The committee wants everyone to clear the paths by {weekday}.",
            "Frost is forecast, so cover anything tender tonight.",
        ),
    ),
    "renovation": Topic(
        subjects=(
            "{room} quote", "Plumber on {weekday}", "{material} samples", "Countertop decision",
            "Updated drawings", "Dumpster rental", "Tile is back-ordered", "Punch list",
            "Shelves around the fireplace",
        ),
        sentences=(
            "The quote for the {room} came in higher than we hoped.",
            "The plumber can come on {weekday} between {time} and noon.",
            "I like the {material} samples, but they show every mark.",
            "We need to decide on the countertop before they can template it.",
            "The electrician wants to move two outlets on the east wall.",
            "The dumpster is booked from {weekday} for a week.",
            "Could you send the drawings with the new measurements?",
            "Let's keep the old fireplace and build the shelves around it.",
            "The tile is back-ordered for {count} weeks.",
            "I'll be home all morning if they need access.",
            "The final invoice is due once the punch list is done.",
            "The {material} looks better in daylight than in the showroom.",
        ),
    ),
    "club": Topic(
        subjects=(
            "Saturday ride: {number} miles", "Hill climb marshals needed",
            "Club jersey order closes {weekday}", "Route change through {town}",
            "Membership renewals", "Workshop night: brakes and gears", "Social ride this weekend",
            "Lights on, everyone",
        ),
        sentences=(
            "Saturday's ride leaves the town square at {time} sharp.",
            "The route is about {number} miles with one long climb.",
            "Please bring a spare tube and a pump; we won't wait for flats twice.",
            "The coffee stop is at {cafe} again, by popular demand.",
            "We're looking for volunteers to marshal the hill climb.",
            "Lights on, the evenings are getting shorter.",
            "The club jersey order closes on {weekday}.",
            "New riders are welcome on the social ride, and no one gets dropped.",
            "The road through {town} is closed for repaving, so we'll take a detour.",
            "Membership renewals are due at the end of {month}.",
            "Thanks to everyone who came out in the rain last week.",
            "The workshop night covers brakes and gears.",
        ),
    ),
    "lighthouse": Topic(
        subjects=(
            "Lighthouse: {component} migration", "Lighthouse {doc} review",
            "Re-plan for {milestone}", "Lighthouse standup notes", "Flaky integration test",
            "{component} {metric} after the cache change", "Decision log: {concern}",
            "Lighthouse demo feedback", "Estimates due {workday}",
        ),
        sentences=(
            "The {component} migration is on track for {workday}.",
            "I left comments on the {doc}, mostly about {concern}.",
            "Can we move the review to {time}?",
            "Staging is green again after last night's fix.",
            "The {metric} graphs look better since the cache change.",
            "Let's cut scope for {milestone} rather than slip the date.",
            "I opened a ticket for the flaky integration test.",
            "The vendor confirmed the API limits are per account, not per key.",
            "Who owns the rollback plan if the migration stalls?",
            "Please add your estimates to the planning sheet before {workday}.",
            "The demo went well; the main question was about {concern}.",
            "We should write the decision down so nobody reopens it next month.",
            "I'll pair with the platform team on the {component} changes this afternoon.",
            "The {doc} now has a section on {concern}.",
        ),
    ),
    "orchard": Topic(
        subjects=(
            "Orchard pilot go-live", "Site {number} offline", "Orchard install guide",
            "Battery life numbers", "Calibration results", "Firmware signing",
            "Orchard support rotation", "Next batch of units",
        ),
        sentences=(
            "Orchard's first pilot site goes live on {workday}.",
            "The sensors at site {number} stopped reporting overnight.",
            "The field team wants a simpler install guide before {milestone}.",
            "Battery life looks closer to {number} days than the thirty we promised.",
            "I shared the calibration results in the project folder.",
            "Can we get the firmware build signed before the site visit?",
            "The dashboard needs a clearer {metric} chart for the customer.",
            "Shipping says the next batch of units arrives on {workday}.",
            "Let's review the support rotation for the pilot weeks.",
            "Remote updates worked on {count} out of five units.",
            "The enclosure redesign fixed the condensation problem.",
            "I'd like a go or no-go decision by the end of the day on {workday}.",
        ),
    ),
    "harbor": Topic(
        subjects=(
            "Harbor Lane: revised {client_thing}", "SOW signed", "Notes from the Harbor Lane call",
            "Phased launch question", "Harbor Lane invoice, phase one", "Client call at {time}",
            "Insurance certificate upload", "Open questions after the workshop",
        ),
        sentences=(
            "Harbor Lane wants the revised {client_thing} by {workday}.",
            "Their legal team signed off on the statement of work.",
            "I attached the notes from this morning's call.",
            "They asked whether we can phase the launch by region.",
            "The invoice for phase one went out on {workday}.",
            "Can you join the client call at {time}? They want to meet the engineers.",
            "Feedback on the {client_thing} was positive, with two small changes.",
            "They're moving offices next month, so expect slower replies.",
            "We should confirm the support hours in writing.",
            "The studio's brand team prefers the darker palette.",
            "I'll send a summary of open questions after the workshop.",
            "Their procurement portal needs us to upload the insurance certificate again.",
        ),
    ),
    "rosiere": Topic(
        subjects=(
            "Café Rosière opening week", "Menu proofs", "POS integration timeline",
            "Staff training on {workday}", "Window decal delivery", "Loyalty card idea",
            "Menu accents: crêpe, purée, jalapeño", "Signage pricing",
            "Rosière: {client_thing} feedback",
        ),
        sentences=(
            "Café Rosière's opening week is booked for {month}.",
            "The owners loved the {client_thing}, especially the hand-drawn icons.",
            "They need the point-of-sale integration live before the soft launch.",
            "Can we print the menus on the heavier stock? The first proof felt thin.",
            "The crème brûlée photo needs retouching before it goes on the boards.",
            "Their manager asked for staff training on {workday} at {time}.",
            "Delivery for the window decals moved to {workday}.",
            "They want a loyalty card that works without an app.",
            "The espresso machine supplier needs the floor plan too.",
            "Please double-check the accents on the menu: crêpe, purée and jalapeño.",
            "We agreed on a fixed price for the signage, not including installation.",
            "The opening party is invitation-only, but we're both on the list.",
        ),
    ),
    "team": Topic(
        subjects=(
            "Offsite agenda", "1:1 moved to {time}", "Final-round candidates", "{month} expenses",
            "New hire starts {workday}", "On-call schedule through {month}", "Team photo at {time}",
            "Review feedback due {workday}", "Desk moves this weekend",
        ),
        sentences=(
            "Reminder that the offsite agenda is in the shared drive.",
            "Can we push our 1:1 to {time}?",
            "We have {count} candidates for the final round next week.",
            "Please submit expenses for {month} by the end of the week.",
            "The new hire starts on {workday}, so let's have the laptop ready.",
            "I'd like everyone to take a proper break over the holidays.",
            "Thanks for covering support while I was out.",
            "The team photo is happening at {time}, by the big window.",
            "Let's rotate who runs {meeting} each week.",
            "Desk moves are scheduled for the weekend; please pack up personal items.",
            "I updated the on-call schedule through {month}.",
            "Feedback for the review cycle is due on {workday}.",
        ),
    ),
    "vendors": Topic(
        subjects=(
            "Contract renewal", "Revised quote", "Purchase order number on the invoice",
            "Security questionnaire", "Support response times", "New billing contact",
            "Premium tier trial", "Damaged delivery", "Quarterly review",
        ),
        sentences=(
            "Our contract renewal is due at the end of {month}.",
            "Could you send a revised quote with the volume discount?",
            "The last invoice listed the wrong purchase order number.",
            "We need the security questionnaire back before we can sign.",
            "Support response times slipped last month; can we talk about it?",
            "Please add our new billing contact to your records.",
            "We'd like to trial the premium tier for {count} weeks.",
            "The delivery arrived damaged; photos attached.",
            "Can we move the quarterly review to {workday} at {time}?",
            "Our finance team pays on thirty-day terms.",
        ),
    ),
    "kitchen": Topic(
        subjects=(
            "A {dish} for the weekend", "{count} weeknight dinners", "The crème brûlée experiments",
            "Spice drawer basics",
        ),
        sentences=(
            "This week's recipe is a slow-cooked {dish} that feeds a crowd.",
            "Toast the spices first; it makes all the difference.",
            "Readers asked for weeknight dinners under thirty minutes, so here are {count}.",
            "Our test kitchen tried {count} versions of crème brûlée so you don't have to.",
            "Day-old rice makes the best fried rice, cold from the fridge.",
            "A squeeze of lemon at the end wakes up almost any stew.",
            "If your bread is dense, give the dough longer to rise somewhere warm.",
            "Seasonal pick: {plant}, roasted with garlic and olive oil.",
            "Café-style pastries at home need cold butter and patience.",
            "Brisket rewards a low oven and a long afternoon.",
        ),
    ),
    "local": Topic(
        subjects=(
            "This week in Larkmoor", "Market news and road work", "Your weekend in Larkmoor",
            "Council notes for {month}",
        ),
        sentences=(
            "The farmers' market moves indoors in {month}.",
            "Road work on Main Street continues until {weekday}.",
            "The library's late opening is back on Thursdays.",
            "Volunteers planted {number} trees along the river path.",
            "The council meets on {weekday} to discuss the new bike lanes.",
            "A new café opened in the old post office building.",
            "Trash pickup moves back a day after the holiday.",
            "The summer fair raised money for the community garden.",
            "Bus route {number} gets an extra evening run.",
            "The public pool reopens after its renovation on {weekday}.",
        ),
    ),
    "industry": Topic(
        subjects=(
            "The {month} issue", "{count} lessons from field deployments",
            "Sensors, batteries and budgets",
        ),
        sentences=(
            "Low-power sensors keep getting cheaper, but installation is still the hard part.",
            "This month we look at {count} ways teams cut {metric} without new hardware.",
            "Field data beats lab data, every time.",
            "Over-the-air firmware updates are now table stakes for new deployments.",
            "Our survey found that most teams still calibrate by hand.",
            "Battery chemistry matters more than most spec sheets admit.",
            "Edge processing reduces data costs but complicates debugging.",
            "Standards bodies are finally converging on a common telemetry format.",
            "A good install guide prevents more support tickets than any dashboard.",
            "Readers shared their worst deployment stories, and we learned a lot.",
        ),
    ),
    "company": Topic(
        subjects=("All-hands notes for {month}", "Company update", "This month at Fennick"),
        sentences=(
            "Thanks to everyone who joined the all-hands on {workday}.",
            "The Orchard pilot is live at its first customer site.",
            "We welcomed {count} new colleagues this month.",
            "The office closes early on {workday} for the summer party.",
            "Our quarterly goals are now in the shared drive.",
            "Please complete the security training by the end of {month}.",
            "The Lighthouse team shipped the new export feature.",
            "This week's lunch-and-learn covers writing good incident reviews.",
            "Parking in the north lot is limited during the repaving.",
            "Remember to book vacation in the shared calendar.",
        ),
    ),
}  # fmt: skip


class Newsletter(NamedTuple):
    """A sender of list mail.

    Attributes:
        name: The display name, which also names the list.
        address: The From address.
        topic: The ``TOPICS`` key its paragraphs come from.
        headlines: Subject templates.
    """

    name: str
    address: str
    topic: str
    headlines: tuple[str, ...]


class Notice(NamedTuple):
    """An automated notification.

    Attributes:
        name: The sender's display name.
        address: The From address.
        subject: The subject template.
        body: The body template, with ``\\n`` between lines.
    """

    name: str
    address: str
    subject: str
    body: str


class Shop(NamedTuple):
    """A business that sends receipts or invoices.

    Attributes:
        name: The display name.
        address: The From address.
        currency: The currency symbol on its prices.
        items: What it sells.
    """

    name: str
    address: str
    currency: str
    items: tuple[str, ...]


class File(NamedTuple):
    """An attachment that conversations can carry.

    Attributes:
        name: The file name template.
        content_type: The MIME type.
        kind: Which deterministic content to use: ``pdf``, ``jpeg``, ``zip`` or ``csv``.
        size: The size in bytes, or the number of rows for ``csv``.
    """

    name: str
    content_type: str
    kind: str
    size: int


PERSONAL_DOMAINS = ("example.com", "example.org", "fenmail.test", "quillpost.test", "wrenmail.test")
TRADE_DOMAINS = (
    "ridgeline-plumbing.test", "copperbeam-electric.test", "tilewright.test",
    "oakhollow-carpentry.test",
)  # fmt: skip
VENDOR_DOMAINS = (
    "brindlecloud.test", "saltbox.test", "copperpot.test", "gristmill-legal.test", "ninebark.test",
)  # fmt: skip
COMPANIES = {
    "fennick.test": "Fennick Instruments",
    "harborlane.test": "Harbor Lane Studio",
    "cafe-rosiere.test": "Café Rosière",
    "brindlecloud.test": "Brindle Cloud",
    "saltbox.test": "Saltbox Print",
    "copperpot.test": "Copperpot Catering",
    "gristmill-legal.test": "Gristmill Legal",
    "ninebark.test": "Ninebark Recruiting",
    "ridgeline-plumbing.test": "Ridgeline Plumbing",
    "copperbeam-electric.test": "Copperbeam Electric",
    "tilewright.test": "Tilewright",
    "oakhollow-carpentry.test": "Oakhollow Carpentry",
}

PERSONAL_NEWSLETTERS = (
    Newsletter(
        "Fernhill Garden Notes", "notes@fernhill.test", "garden",
        ("What to plant in {month}", "The {plant} issue", "Getting ready for frost",
         "Seed saving for beginners"),
    ),
    Newsletter("The Quiet Kettle", "hello@quietkettle.test", "kitchen", TOPICS["kitchen"].subjects),
    Newsletter("Larkmoor Weekly", "weekly@larkmoor.test", "local", TOPICS["local"].subjects),
    Newsletter(
        "Cobbleworth Cycling Club", "rides@cobbleworth.test", "club",
        ("Rides this weekend", "Club news for {month}", "Jersey order reminder",
         "Winter training plan"),
    ),
    Newsletter(
        "Driftmoor Air", "offers@driftmoor-air.test", "travel",
        ("Fares to {city} this {month}", "Weekend getaways from your airport",
         "Travel ideas for {month}"),
    ),
)  # fmt: skip

WORK_NEWSLETTERS = (
    Newsletter(
        "Instrumentation Monthly", "newsletter@instrumentation-monthly.test", "industry",
        TOPICS["industry"].subjects,
    ),
    Newsletter(
        "Fennick All-Hands Notes", "allhands@lists.fennick.test", "company",
        TOPICS["company"].subjects,
    ),
    Newsletter(
        "Brindle Cloud", "news@brindlecloud.test", "industry",
        ("What's new in Brindle Cloud for {month}", "Product update",
         "Your {month} platform digest"),
    ),
)  # fmt: skip

PERSONAL_NOTICES = (
    Notice(
        "Parcelwick Delivery", "tracking@parcelwick.test",
        "Your package {code} is out for delivery",
        "Good news: package {code} is on the truck today.\nExpect it between {time} and 6:00.\n"
        "Track it at https://www.parcelwick.test/t/{code}",
    ),
    Notice(
        "Parcelwick Delivery", "tracking@parcelwick.test", "Package {code} was delivered",
        "Package {code} was left at your front door at {time}.\n"
        "Not yours? Tell us at https://www.parcelwick.test/help",
    ),
    Notice(
        "Quarryhill Savings", "alerts@quarryhill.test", "New sign-in to your Quarryhill account",
        "We noticed a new sign-in to your account on {weekday} at {time}.\n"
        "If this was you, there's nothing to do.\n"
        "If not, call the number on the back of your card.",
    ),
    Notice(
        "Quarryhill Savings", "statements@quarryhill.test", "Your {month} statement is ready",
        "Your statement for {month} is ready in online banking.\n"
        "We never ask for your password by email.",
    ),
    Notice(
        "Gablestone Energy", "billing@gablestone.test", "Your energy bill for {month}",
        "Your bill for {month} is ready, and we'll collect it in {count} days.\n"
        "See your usage at https://my.gablestone.test/usage",
    ),
    Notice(
        "Brightfern Library", "holds@brightfern-library.test", "Your hold is ready to pick up",
        "Your hold on {book} is waiting at the front desk.\nWe'll keep it for {count} days.",
    ),
    Notice(
        "Pinecomb", "notify@pinecomb.test", "{first} commented on your photo",
        "{first} commented on your photo: Love this one!\n"
        "See the conversation at https://pinecomb.test/p/{code}",
    ),
    Notice(
        "Driftmoor Air", "noreply@driftmoor-air.test", "Check-in is open for your flight to {city}",
        "Check-in is now open for booking {code} to {city}.\n"
        "Check in at https://www.driftmoor-air.test/checkin/{code}",
    ),
)  # fmt: skip

WORK_NOTICES = (
    Notice(
        "Fennick CI", "ci@ci.fennick.test", "[ci] Build #{number} failed on main",
        "Build #{number} of lighthouse/main failed at the integration step.\n"
        "Logs: https://ci.fennick.test/builds/{number}",
    ),
    Notice(
        "Fennick CI", "ci@ci.fennick.test", "[ci] Build #{number} passed on main",
        "Build #{number} of orchard/main passed in {count} minutes.\n"
        "Details: https://ci.fennick.test/builds/{number}",
    ),
    Notice(
        "Fennick Tracker", "tracker@tracker.fennick.test",
        "[LH-{number}] Assigned to you: {component} {concern}",
        "LH-{number} was assigned to you.\nSummary: {component} {concern}\n"
        "Open it at https://tracker.fennick.test/LH-{number}",
    ),
    Notice(
        "Fennick People", "people@people.fennick.test", "Your {month} expense report was approved",
        "Your expense report for {month} was approved and will be paid with the next payroll.",
    ),
    Notice(
        "Fennick IT", "it-help@fennick.test", "Your password expires in {count} days",
        "Your network password expires in {count} days.\n"
        "Change it at https://id.fennick.test/password",
    ),
    Notice(
        "Brindle Cloud", "alerts@brindlecloud.test", "Resolved: {metric} alert on {component}",
        "The {metric} alert on {component} resolved at {time} UTC.\n"
        "Timeline: https://status.brindlecloud.test/incidents/{number}",
    ),
)  # fmt: skip

INVITE_TITLES = (
    "Lighthouse planning", "{component} design review", "Orchard site visit prep",
    "Harbor Lane check-in", "Café Rosière menu review", "1:1", "{meeting}",
)  # fmt: skip

PERSONAL_SHOPS = (
    Shop("Quillon Hardware", "receipts@quillon.test", "$",
         ("brass hinges", "wood glue", "sandpaper assortment", "masonry drill bit", "LED bulbs")),
    Shop("Saltmarsh Grocers", "orders@saltmarsh.test", "$",
         ("sourdough loaf", "free-range eggs", "jalapeño relish", "coffee beans", "oat milk")),
    Shop("Wrenfield Books", "orders@wrenfield.test", "€",
         ("The Salt Road (paperback)", "A Map of Small Hours", "Field Guide to Mosses")),
    Shop("Hollowbeck Outfitters", "shop@hollowbeck.test", "$",
         ("rain jacket", "merino socks", "trail shoes", "headlamp")),
    Shop("Pebblegate Pharmacy", "pharmacy@pebblegate.test", "$",
         ("sunscreen", "bandages", "throat lozenges")),
)  # fmt: skip

WORK_SHOPS = (
    Shop("Brindle Cloud", "billing@brindlecloud.test", "$",
         ("compute hours", "object storage", "support plan")),
    Shop("Saltbox Print", "accounts@saltbox.test", "€",
         ("menu boards", "business cards", "window decals")),
    Shop("Copperpot Catering", "invoices@copperpot.test", "$",
         ("team lunch for 14", "coffee service", "pastry platter")),
)  # fmt: skip

RECEIPT_SUBJECTS = (
    "Your receipt from {shop} (order #{order})", "Order #{order} confirmed",
    "Invoice {order} from {shop}",
)  # fmt: skip

JUNK = (
    ("Prize Notification", "winner@lucky-draw.invalid", "You have been selected for a reward"),
    ("Account Security", "security@verify-now.invalid", "Unusual activity: confirm your details"),
    ("Flash Deals", "deals@flash-offer.invalid", "90% off ends tonight!!!"),
    ("Parcel Service", "delivery@parcel-notice.invalid", "Missed delivery: reschedule now"),
    ("Investment Desk", "advisor@quick-returns.invalid", "Double your savings in 30 days"),
)

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

PERSONAL_FILES = (
    File("IMG_{number}{number}.jpg", "image/jpeg", "jpeg", 28_000),
    File("photo-{code}.jpg", "image/jpeg", "jpeg", 36_000),
    File("tickets-{code}.pdf", "application/pdf", "pdf", 14_000),
    File("itinerary.pdf", "application/pdf", "pdf", 22_000),
    File("quote-{number}.pdf", "application/pdf", "pdf", 18_000),
)

WORK_FILES = (
    File("notes-{month}.docx", DOCX, "zip", 16_000),
    File("budget-{month}.xlsx", XLSX, "zip", 11_000),
    File("{component}-design.pdf", "application/pdf", "pdf", 26_000),
    File("site-{number}-readings.csv", "text/csv", "csv", 300),
    File("invoice-{number}.pdf", "application/pdf", "pdf", 15_000),
)

GREETINGS = ("Hi {first},", "Hello {first},", "{first},", "Hey {first}!", "Morning {first},")
GROUP_GREETINGS = ("Hi all,", "Hi everyone,", "Hello all,", "Morning everyone,")
SIGNOFFS = ("Thanks,", "Best,", "Cheers,", "Talk soon,", "Kind regards,", "All the best,")

TITLES = (
    "Engineer", "Senior Engineer", "Product Manager", "Designer", "Operations Lead",
    "Account Manager", "Field Technician", "Office Manager", "Director of Engineering",
    "Data Analyst",
)  # fmt: skip
