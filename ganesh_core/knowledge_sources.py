"""Extract a narrow, reproducible slice of Simple English Wikipedia and local CNXML."""

from pathlib import Path
import bz2, hashlib, json, re, shutil, time
import xml.etree.ElementTree as ET
from ganesh_core.base_v3_packer import extract_openstax_stem_documents

ROOT = Path("raw_data/knowledge")
DATA = Path("datasets/knowledge")
SHA = "45d9dbd784f43f9d046787f218cc9adb7cac0e1b"
# Topic candidates are explicit to avoid selecting biographies by popularity.
TOPICS = {
    "time": """January February March April May June July August September October November December Monday Tuesday Wednesday Thursday Friday Saturday Sunday Day Week Year Time Calendar Month Hour Minute Second Morning Afternoon Evening Night Noon Midnight Season Spring Summer Autumn Winter Solstice Equinox Date Decade Century Millennium Clock Watch Sundial Stopwatch Yesterday Tomorrow Sunrise Sunset Length Width Height Mass Temperature Volume Speed Distance Area Weight Measurement Metre Kilometre Centimetre Millimetre Inch Foot Mile Yard Gram Kilogram Litre Gallon Pound Ounce Tonne Unit Number Counting Addition Subtraction Multiplication Division Fraction Percentage Decimal Integer Zero One Two Three Triangle Square Rectangle Circle Pentagon Hexagon Polygon Angle Radius Diameter Cube Sphere Direction North South East West Compass Latitude Longitude Map Scale Symmetry Parallel Ratio Probability Average Mathematics Geometry Algebra Arithmetic""",
    "science": """Sun Moon Mercury Venus Earth Mars Jupiter Saturn Uranus Neptune Pluto Planet Star Galaxy Universe Orbit Eclipse Asteroid Comet Meteorite Astronomy Telescope Gravity Force Motion Acceleration Friction Energy Work Power Heat Pressure Sound Light Reflection Refraction Shadow Lens Colour Rainbow Spectrum Radiation Electricity Magnet Magnetism Current Voltage Resistance Battery Circuit Lightning Electron Proton Neutron Atom Molecule Element Compound Chemistry Physics Gas Liquid Solid Plasma Water Ice Steam Evaporation Condensation Freezing Melting Boiling Sublimation Solution Mixture Density Acid Base Salt Metal Oxygen Hydrogen Carbon Nitrogen Helium Iron Gold Silver Sodium Copper Calcium Aluminium Silicon Sulfur Chlorine Neon Potassium Uranium Chemical_reaction Air Atmosphere Weather Rain Snow Hail Fog Cloud Wind Thunder Storm Hurricane Tornado Cyclone Climate Glacier River Ocean Lake Mountain Valley Island Desert Beach Rock Soil Sand Mineral Volcano Earthquake Tsunami Erosion Fossil Continent Lava Magma Tide Flood Drought Earth_science Solar_System Milky_Way Outer_space Water_cycle Carbon_dioxide Water_vapour Ozone_layer Greenhouse_effect Global_warming Electromagnetic_radiation Solar_energy Wind_power Renewable_energy Temperature Thermometer Barometer Satellite Geology Magnet Earth%27s_atmosphere""",
    "life": """Life Biology Animal Plant Tree Leaf Flower Fruit Seed Root Stem Bark Grass Forest Rainforest Ecosystem Habitat Environment Ecology Species Evolution Adaptation Food_chain Photosynthesis Chlorophyll Respiration Cell DNA Gene Tissue Organ Heart Blood Lung Liver Kidney Stomach Brain Skin Bone Muscle Skeleton Eye Ear Nose Tongue Mouth Tooth Hand Leg Hair Human Mammal Bird Fish Reptile Amphibian Insect Butterfly Bee Ant Spider Worm Snail Frog Snake Turtle Whale Dolphin Elephant Tiger Lion Dog Cat Cow Horse Goat Sheep Penguin Eagle Parrot Chicken Duck Monkey Bear Kangaroo Bat Fungi Fungus Mushroom Bacteria Algae Coral Shark Octopus Oak Pine Bamboo Cactus Moss Rose Wheat Rice Maize Apple Banana Orange Mango Potato Tomato Carrot Onion Cotton Nutrition Protein Fat Vitamin Carbohydrate Digestion Oxygen Pollination Reproduction Biodiversity Conservation Pollution Recycling Ocean_plastic Zoology Botany Vertebrate Invertebrate""",
    "geography": """India Bihar Karnataka Bengaluru Bangalore Patna Delhi Mumbai Kolkata Chennai Hyderabad Pune Jaipur Agra Kerala Rajasthan Gujarat Maharashtra Punjab Odisha Assam Goa Telangana Sikkim Manipur Nagaland Meghalaya Mizoram Tripura Jharkhand Chhattisgarh Ladakh Chandigarh Ganges Yamuna Himalayas Asia Europe Africa Australia Antarctica Brazil Japan Canada Italy France China Germany Russia Spain Nepal Bhutan Bangladesh Pakistan Sri_Lanka Maldives Indonesia Malaysia Singapore Vietnam Thailand Iran Iraq Turkey Egypt Kenya Nigeria Ethiopia Ghana Morocco Argentina Chile Peru Mexico Cuba Greenland Iceland Norway Sweden Finland Denmark Poland Ireland Greece Portugal Austria Switzerland Belgium Netherlands New_Zealand United_Kingdom United_States South_Africa South_Korea Saudi_Arabia United_Arab_Emirates North_America South_America Pacific_Ocean Atlantic_Ocean Indian_Ocean Arctic_Ocean Mount_Everest New_Delhi West_Bengal Uttar_Pradesh Madhya_Pradesh Tamil_Nadu Andhra_Pradesh Taj_Mahal London Tokyo Paris Rome Ottawa Canberra Berlin Beijing Madrid Lisbon Kathmandu Dhaka Cairo Seoul Moscow Dubai Nile Amazon_River Sahara Alps Andes Equator Oceania Geography Arctic Eurasia""",
    "society": """History Society Government Democracy Republic Monarchy Parliament Constitution Law Election Voting President Minister Citizen Country Nation City Village Town State Capital Economy Money Currency Trade Market Bank Agriculture Industry Transport Education School University Teacher Student Library Museum Art Music Dance Theatre Literature Poetry Language English Hindi Sanskrit Tamil Bengali Marathi Writing Alphabet Book Newspaper Printing Religion Culture Festival Diwali Holi Christmas Calendar Sport Football Cricket Chess Olympic_Games Ancient_Egypt Ancient_Rome Industrial_Revolution Renaissance Mahatma_Gandhi Indian_independence_movement United_Nations World_War_I World_War_II Archaeology Civilization Community Family Friendship Communication Economics Commerce Tax Business Employment Railway Road Navigation Exploration Invention Science Technology Human_rights""",
    "objects": """Wheel Lever Pulley Gear Screw Machine Engine Motor Pump Bicycle Car Bus Train Ship Boat Aeroplane Airplane Helicopter Rocket Bridge Building House Window Door Chair Table Bed Lamp Mirror Glass Bottle Cup Plate Spoon Fork Knife Bowl Box Bag Clothes Clothing Shoe Umbrella Key Lock Pencil Pen Paper Ink Scissors Ruler Blackboard Chalk Rubber Plastic Wood Steel Brick Concrete Cement Soap Sponge Cloth Silk Wool Leather Ceramic Candle Refrigerator Oven Stove Kitchen Food Bread Milk Cheese Butter Sugar Honey Tea Coffee Juice Chocolate Flour Cooking Baking Soap Cleaning Washing_machine Radio Television Telephone Camera Computer Keyboard Mouse Printer Internet Email Software Hardware Robot Calculator Smartphone Clock Cable Wire Switch Fan Light_bulb Elevator Escalator Tool Hammer Nail Rope Magnet Battery Bicycle Tyre Ladder Toy Ball Ticket Envelope Bicycle_chain Fuel Petrol Oil Coal Fire Smoke Steam_engine Engine Train_station Traffic_light Airport Tunnel Factory""",
}


def guard():
    if shutil.disk_usage(".").free < 21 * 1024**3:
        raise RuntimeError("disk floor")


def books():
    for book in ("contemporary-mathematics", "physics", "biology-bundle", "astronomy"):
        loc = Path("raw_data/openstax/osbooks-" + book)
        meta = dict(
            license=(loc / "LICENSE").read_text().splitlines()[0],
            revision=json.loads((loc / "commit.json").read_text())["sha"],
        )
        for text, path in extract_openstax_stem_documents(loc, max_doc_tokens=1650):
            if 700 < len(text) < 5800 and not re.search(
                r"(?i)\b(?:figure|diagram|image|shown below|exercise|solution|table \d)\b|<\||\[link\]",
                text,
            ):
                yield dict(source=path, text=text, book=book, **meta)


def wiki():
    import mwparserfromhell as mw

    titles = {
        t.replace("_", " "): g for g, words in TOPICS.items() for t in words.split()
    }
    titles.update(
        {
            "Mercury (planet)": "science",
            "Mars (planet)": "science",
            "Saturn (planet)": "science",
            "Spring (season)": "time",
            "Cell (biology)": "life",
            "Work (physics)": "science",
            "Current (electricity)": "science",
            "Earth (planet)": "science",
        }
    )
    source = ROOT / "simple.xml.bz2"
    dec = bz2.BZ2Decompressor()
    parser = ET.XMLPullParser(["end"])
    digest = hashlib.sha1()
    with source.open("rb") as f:
        while not dec.eof:
            data = f.read(262144)
            if not data:
                if time.time() - source.stat().st_mtime > 180:
                    raise RuntimeError("incomplete dump")
                time.sleep(2)
                continue
            digest.update(data)
            parser.feed(dec.decompress(data))
            for _, page in parser.read_events():
                if not page.tag.endswith("}page"):
                    continue
                title = page.findtext("{*}title")
                if title in titles and page.find("{*}redirect") is None:
                    rev = page.find("{*}revision")
                    rid = rev.findtext("{*}id")
                    raw = rev.findtext("{*}text") or ""
                    lead = raw.split("\n==")[0]
                    code = mw.parse(lead)
                    for tag in list(code.filter_tags(recursive=False)):
                        if tag.tag.lower() in ("ref", "gallery", "table", "math"):
                            code.remove(tag)
                    for link in list(code.filter_wikilinks(recursive=False)):
                        if ":" in str(link.title):
                            code.remove(link)
                    text = " ".join(code.strip_code().split())
                    if 100 < len(text) < 8000 and not re.search(
                        r"(?i)may refer to|can refer to|disambiguation|\{\{|\[\[|<\||\bthumb\b",
                        text,
                    ):
                        yield dict(
                            title=title,
                            topic=titles[title],
                            text=text,
                            article=page.findtext("{*}id"),
                            revision=rid,
                            source="https://simple.wikipedia.org/w/index.php?oldid="
                            + rid,
                            license="CC BY-SA 4.0, see page history",
                            section="lead",
                        )
                page.clear()
    parser.close()
    if digest.hexdigest() != SHA:
        raise ValueError(digest.hexdigest())


if __name__ == "__main__":
    import sys

    guard()
    for name, func in [("books", books), ("wiki", wiki)]:
        if name not in sys.argv:
            continue
        tmp = DATA / (name + ".part")
        with tmp.open("w") as f:
            for row in func():
                print(json.dumps(row, ensure_ascii=False), file=f, flush=True)
        tmp.replace(DATA / (name + ".jsonl"))
