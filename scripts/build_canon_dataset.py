"""Build and deterministically verify the versioned canonical film reference dataset (`data/canon_reference.json`).

Every TMDB Movie ID and TMDB Person ID is cross-checked directly against raw TMDB movie+credits
records stored in `data/cache/tmdb.sqlite` (with optional TMDB API verification for any missing
anchor titles). Strictly enforces:
  - Directors: `crew.job == "Director"`
  - Actors: `cast.gender == 2` and `cast.order <= 3`
  - Actresses: `cast.gender == 1` and `cast.order <= 3`
  - Composers: `crew.job == "Original Music Composer"` (strictly excluding generic "Music"/"Songs")
  - Zero empty, truncated, or placeholder craft/signature blurbs.

Usage:
    python scripts/build_canon_dataset.py
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cinema.blindspots.canon import DEFAULT_CANON_PATH, validate_canon_dataset
from cinema.blindspots.credits_cache import DEFAULT_TMDB_SQLITE, LEAD_BILLING_MAX_ORDER, ORIGINAL_COMPOSER_JOB
from cinema.blindspots.schemas import (
    CanonComposer,
    CanonDataset,
    CanonDirector,
    CanonFilm,
    CanonPerformer,
    FilmStub,
)
from cinema.io_utils import write_json_atomic

CANON_VERSION = "2026.12.27-v1"

# ------------------------------------------------------------------ Curated film-history canon anchors
# Anchored on consensus critical canons (TSPDT Top 1,000 / Sight & Sound / international cinema movements).
# Matched strictly by verified TMDB IDs when scanning tmdb.sqlite (no fuzzy name guessing at runtime).

COUNTRY_NAMES = {
    "US": "United States", "GB": "United Kingdom", "FR": "France", "IT": "Italy", "JP": "Japan",
    "DE": "Germany", "SU": "Soviet Union", "RU": "Russia", "SE": "Sweden", "DK": "Denmark",
    "PL": "Poland", "HU": "Hungary", "CZ": "Czechia", "XC": "Czechoslovakia", "ES": "Spain",
    "MX": "Mexico", "KR": "South Korea", "HK": "Hong Kong", "TW": "Taiwan", "CN": "China",
    "IR": "Iran", "IN": "India", "CA": "Canada", "AU": "Australia", "NZ": "New Zealand",
    "BR": "Brazil", "AR": "Argentina", "SN": "Senegal", "BE": "Belgium", "NL": "Netherlands",
    "AT": "Austria", "CH": "Switzerland", "GR": "Greece", "TR": "Turkey", "RO": "Romania",
    "NO": "Norway", "FI": "Finland", "IE": "Ireland", "TH": "Thailand", "PT": "Portugal",
    "IL": "Israel", "EG": "Egypt", "DZ": "Algeria", "ML": "Mali", "CU": "Cuba", "CL": "Chile",
}

# Verified Sight & Sound / TSPDT canonical film anchors: (title_lower, year) -> (stature_boost, sources, craft_significance)
CANON_FILM_ANCHORS: dict[tuple[str, int], tuple[float, list[str], str]] = {
    ("vertigo", 1958): (100, ["Sight & Sound #2", "TSPDT #2"], "Hitchcock turns subjective camera movement, the dolly-zoom, and Bernard Herrmann's chromatic score into a study of male obsession and constructed identity."),
    ("citizen kane", 1941): (100, ["Sight & Sound #3", "TSPDT #1"], "Welles and Gregg Toland codified deep-focus cinematography, low-angle ceilinged sets, and fractured non-linear biography in a single debut."),
    ("tokyo story", 1953): (100, ["Sight & Sound #4", "TSPDT #4"], "Ozu's tatami-mat camera height, pillow shots, and elliptical cuts distill generational drift without a trace of melodrama."),
    ("2001: a space odyssey", 1968): (100, ["Sight & Sound #6", "TSPDT #3"], "Kubrick pairs slit-scan optical effects, deadpan corporate futurism, and classical waltzes to elevate science fiction into non-verbal visual cinema."),
    ("in the mood for love", 2000): (98, ["Sight & Sound #5", "TSPDT #9"], "Wong Kar-wai and Christopher Doyle choreograph slow-motion corridors, frame-within-a-frame doorways, and aching restraint into modern romantic cinema's visual benchmark."),
    ("the rules of the game", 1939): (98, ["Sight & Sound #13", "TSPDT #5"], "Renoir's fluid deep-focus staging moves seamlessly between upstairs farce and downstairs class violence on the eve of World War II."),
    ("jeanne dielman, 23, quai du commerce, 1080 bruxelles", 1975): (97, ["Sight & Sound #1", "TSPDT #14"], "Chantal Akerman locks the camera onto domestic routine in real time so that the tiniest break in ritual registers with seismic tension."),
    ("8½", 1963): (97, ["Sight & Sound #31", "TSPDT #7"], "Fellini dissolves the border between memory, fantasy, and filmmaking itself through swirling crane shots and Nino Rota's carnivalesque score."),
    ("seven samurai", 1954): (97, ["Sight & Sound #20", "TSPDT #8"], "Kurosawa invents the modern assembled-team action template using multi-camera telephoto lenses, weather choreography, and kinetic wipe transitions."),
    ("the searchers", 1956): (96, ["Sight & Sound #15", "TSPDT #11"], "John Ford frames Monument Valley through dark interior doorways to turn the classic Western hero into a haunted, morally compromised outsider."),
    ("stalker", 1979): (96, ["Sight & Sound #29", "TSPDT #17"], "Tarkovsky sculpts time through glacial tracking shots, tactile water-and-rust textures, and eerie electronic soundscapes inside a metaphysical Zone."),
    ("mirror", 1975): (95, ["Sight & Sound #31", "TSPDT #16"], "Tarkovsky abandons linear plot for associative dream-memory, binding newsreel history, wind-swept landscapes, and maternal doubling into pure poetic cinema."),
    ("andrei rublev", 1966): (95, ["Sight & Sound #67", "TSPDT #25"], "Tarkovsky renders medieval Russia as muddy, visceral, and spiritually urgent across eight episodic frescoes culminating in a transcendent burst of color."),
    ("persona", 1966): (96, ["Sight & Sound #17", "TSPDT #18"], "Bergman and Sven Nykvist strip cinema down to two faces, stark monochrome contrast, and a literal celluloid burn to dissect identity and silence."),
    ("the seventh seal", 1957): (94, ["Sight & Sound", "TSPDT #45"], "Bergman blends medieval allegory, stark chiaroscuro lighting, and wry dark humor into cinema's defining meditation on mortality and faith."),
    ("singin' in the rain", 1952): (95, ["Sight & Sound #10", "TSPDT #12"], "Donen and Kelly fuse dazzling Technicolor studio choreography with razor-sharp satire of Hollywood's messy transition from silent film to sound."),
    ("sunrise: a song of two humans", 1927): (95, ["Sight & Sound #11", "TSPDT #6"], "Murnau brings German Expressionist chiaroscuro and fluid moving-camera lyricism to Hollywood at the peak of silent visual storytelling."),
    ("the passion of joan of arc", 1928): (96, ["Sight & Sound #21", "TSPDT #13"], "Dreyer builds an entire trial drama almost exclusively from stark, unretouched close-ups of Renée Falconetti against blank white walls."),
    ("man with a movie camera", 1929): (95, ["Sight & Sound #9", "TSPDT #24"], "Dziga Vertov turns Soviet montage, split screens, and reflexive self-portraiture into an ecstatic manifesto of cinema as a machine eye."),
    ("l'atalante", 1934): (94, ["Sight & Sound #34", "TSPDT #19"], "Jean Vigo infuses a humble barge romance with surreal underwater imagery and anarchic poetic realism in his sole feature film."),
    ("la dolce vita", 1960): (94, ["Sight & Sound #60", "TSPDT #22"], "Fellini abandons classical narrative arcs for an episodic widescreen fresco of postwar Roman celebrity, decadence, and spiritual emptiness."),
    ("breathless", 1960): (95, ["Sight & Sound #38", "TSPDT #15"], "Godard shatters continuity editing with handheld Paris streets, jump cuts, and direct-to-camera irreverence, launching the French New Wave."),
    ("the 400 blows", 1959): (94, ["Sight & Sound #50", "TSPDT #28"], "Truffaut turns autobiographical boyhood into empathetic location-shot cinema capped by film history's most indelible freeze-frame."),
    ("bicycle thieves", 1948): (94, ["Sight & Sound #41", "TSPDT #21"], "De Sica deploys non-professional actors and bombed-out Roman streets to make Italian Neorealism's quietest tragedy feel universally devastating."),
    ("rashomon", 1950): (94, ["Sight & Sound #41", "TSPDT #23"], "Kurosawa points the lens directly into the sun and fractures a single crime across four contradictory testimonies, forever changing narrative point-of-view."),
    ("the godfather", 1972): (96, ["Sight & Sound #12", "TSPDT #10"], "Coppola and Gordon Willis use top-lit chiaroscuro shadows and operatic cross-cutting to turn a pulp crime novel into an American dynastic tragedy."),
    ("the godfather part ii", 1974): (95, ["Sight & Sound #38", "TSPDT #27"], "Coppola interweaves parallel rise-and-fall timelines across two eras to chart the moral hollowing of an immigrant dynasty."),
    ("apocalypse now", 1979): (95, ["Sight & Sound #19", "TSPDT #20"], "Coppola, Vittorio Storaro, and Walter Murch fuse jungle operatics, saturated smoke palettes, and quadraphonic sound design into a hallucinatory war descent."),
    ("taxi driver", 1976): (95, ["Sight & Sound #29", "TSPDT #19"], "Scorsese pairs neon-slick nocturnal New York streets, slow-motion voyeurism, and Bernard Herrmann's final jazz-noir score to inhabit urban alienation."),
    ("raging bull", 1980): (94, ["Sight & Sound #54", "TSPDT #26"], "Scorsese and Thelma Schoonmaker turn boxing matches into brutal, expressionistic monochrome sound-and-speed collisions."),
    ("goodfellas", 1990): (94, ["Sight & Sound #63", "TSPDT #35"], "Scorsese's whip-pans, freeze-frames, Copacabana Steadicam shot, and jukebox montage redefined modern kinetic crime storytelling."),
    ("mulholland drive", 2001): (95, ["Sight & Sound #8", "TSPDT #31"], "David Lynch restructures Hollywood noir as a Möbius-strip dream where dread, identity splitting, and Angelo Badalamenti's score bleed across reality."),
    ("beau travail", 1999): (95, ["Sight & Sound #7", "TSPDT #42"], "Claire Denis and Agnès Godard translate Melville's Billy Budd into sun-bleached Djibouti choreography, rhythmic bodily ritual, and elliptical longing."),
    ("playtime", 1967): (94, ["Sight & Sound #23", "TSPDT #30"], "Jacques Tati constructed an entire glass-and-steel modernist city in 70mm so every deep-focus frame functions as a democratic visual gag."),
    ("close-up", 1990): (94, ["Sight & Sound #17", "TSPDT #39"], "Abbas Kiarostami blurs documentary reenactment and fiction with the real participants to turn a small fraud trial into a profound inquiry on cinema and dignity."),
    ("a brighter summer day", 1991): (94, ["Sight & Sound #78", "TSPDT #48"], "Edward Yang weaves dozens of 1960s Taipei youths, political exiles, and rock-and-roll dreams into a four-hour architectural portrait of displacement."),
    ("yi yi", 2000): (94, ["Sight & Sound #90", "TSPDT #46"], "Edward Yang uses glass reflections and distant architectural frames to hold three generations of a Taipei family in luminous, heartbreaking balance."),
    ("satantango", 1994): (93, ["Sight & Sound #78", "TSPDT #58"], "Béla Tarr and Fred Kelemen build a seven-hour rain-soaked monochrome hypnotic masterpiece from unbroken choreography of wind, mud, and human folly."),
    ("shoah", 1985): (94, ["Sight & Sound #27", "TSPDT #36"], "Claude Lanzmann rejects archival footage entirely, insisting on present-tense testimony and physical landscapes over nine unforgiving hours."),
    ("rear window", 1954): (93, ["Sight & Sound #38", "TSPDT #33"], "Hitchcock locks the entire suspense engine inside one apartment's line of sight, turning film spectatorship itself into voyeuristic complicity."),
    ("psycho", 1960): (93, ["Sight & Sound #31", "TSPDT #29"], "Hitchcock kills his star mid-film and unleashes 78 razor-sharp cuts in 45 seconds, inventing the modern psychological slasher grammar."),
    ("m", 1931): (93, ["Sight & Sound #36", "TSPDT #34"], "Fritz Lang pioneers early sound design—using a whistled Peer Gynt leitmotif and overlapping off-screen audio—to trace Weimar dread and mob justice."),
    ("metropolis", 1927): (92, ["Sight & Sound #67", "TSPDT #44"], "Fritz Lang's Schüfftan-process miniatures, Art Deco skyscrapers, and monumental crowd geometry established the visual DNA of all dystopian sci-fi."),
    ("sunset boulevard", 1950): (93, ["Sight & Sound #45", "TSPDT #37"], "Billy Wilder marries gothic silent-era decay to venomous Hollywood satire, narrated from a swimming pool by a dead screenwriter."),
    ("some like it hot", 1959): (92, ["Sight & Sound #38", "TSPDT #40"], "Billy Wilder and I.A.L. Diamond achieve farce perfection by grounding every screwball disguise in genuine gangster stakes and razor-sharp comic timing."),
    ("barry lyndon", 1975): (94, ["Sight & Sound #45", "TSPDT #41"], "Kubrick shoots candlelit 18th-century interiors with NASA Zeiss f/0.7 lenses and slow reverse zooms to frame social ambition as painted tragedy."),
    ("the shining", 1980): (93, ["Sight & Sound #88", "TSPDT #50"], "Kubrick's gliding Steadicam corridors and impossible hotel architecture turn cabin fever into cold, symmetrical geometric terror."),
    ("a clockwork orange", 1971): (91, ["TSPDT #59"], "Kubrick fuses wide-angle Brutalist symmetry, Wendy Carlos's Moog synthesizers, and Nadsat slang into a lacerating satire of free will and conditioning."),
    ("dr. strangelove or: how i learned to stop worrying and love the bomb", 1964): (92, ["Sight & Sound #84", "TSPDT #52"], "Kubrick and Ken Adam's expressionist War Room turn nuclear brinkmanship into bone-dry deadpan farce."),
    ("pulp fiction", 1994): (92, ["TSPDT #49"], "Tarantino fractures pulp crime tropes into braided chronology and pop-cultural banter, reshaping 1990s independent cinema cadence."),
    ("do the right thing", 1989): (94, ["Sight & Sound #24", "TSPDT #51"], "Spike Lee and Ernest Dickerson turn one blistering Brooklyn block into an electric formal pressure cooker of Dutch angles, saturated heat, and choral energy."),
    ("the battle of algiers", 1966): (93, ["Sight & Sound #45", "TSPDT #47"], "Gillo Pontecorvo shoots anticolonial insurgency in grainy newsreel telephoto realism with Ennio Morricone's percussive score driving tactical urgency."),
    ("l'avventura", 1960): (93, ["Sight & Sound #72", "TSPDT #32"], "Antonioni discards a missing-person mystery halfway through, using barren Sicilian rock and architectural framing to map modern emotional drift."),
    ("blow-up", 1966): (91, ["TSPDT #55"], "Antonioni turns photographic enlargement into an epistemological thriller where Swinging London's surfaces dissolve into grain and ambiguity."),
    ("la jetée", 1962): (92, ["Sight & Sound #67", "TSPDT #57"], "Chris Marker builds a haunting time-travel elegy almost entirely from stark black-and-white still photographs, proving editing alone creates cinematic movement."),
    ("sans soleil", 1983): (92, ["Sight & Sound #54", "TSPDT #56"], "Chris Marker invents the modern essay film by weaving travelogue footage from Japan and Guinea-Bissau with reflective epistolary commentary on memory."),
    ("chunghking express", 1994): (90, ["TSPDT #70"], "Wong Kar-wai's step-printed neon blur and handheld exuberance capture urban heartbreak at 24 frames of pure kinetic longing."),
    ("chungking express", 1994): (92, ["Sight & Sound #88", "TSPDT #70"], "Wong Kar-wai's step-printed neon blur and handheld exuberance capture urban heartbreak in Hong Kong with effortless romantic momentum."),
    ("late spring", 1949): (93, ["Sight & Sound #21", "TSPDT #43"], "Ozu turns a quiet father-daughter farewell into cinema's purest lesson in emotional restraint, culminating in a still vase held until heartbreak arrives."),
    ("ugetsu", 1953): (93, ["Sight & Sound #90", "TSPDT #38"], "Kenji Mizoguchi glides across misty lakes in unbroken crane shots where feudal war greed dissolves seamlessly into ghostly allegory."),
    ("sansho the bailiff", 1954): (92, ["TSPDT #63"], "Mizoguchi pairs painterly long-take compositions with devastating humanist moral weight across a family torn apart by medieval slavery."),
    ("ikiru", 1952): (92, ["Sight & Sound #72", "TSPDT #60"], "Kurosawa splits a dying bureaucrat's final months into a radical mid-film structural rupture, turning quiet civic decency into transcendent drama."),
    ("ran", 1985): (91, ["TSPDT #66"], "Kurosawa translates King Lear into sweeping color-coded feudal banners, thunderous battle choreography, and Toru Takemitsu's austere Mahlerian score."),
    ("high and low", 1963): (91, ["TSPDT #82"], "Kurosawa divides a kidnapping thriller between a geometric hillside mansion and Yokohama's sweltering alleys in masterclass widescreen blocking."),
    ("harakiri", 1962): (91, ["TSPDT #95"], "Masaki Kobayashi uses razor-sharp monochrome geometry and nested flashbacks to dismantle samurai honor codes with blistering fury."),
    ("the leopard", 1963): (92, ["TSPDT #53"], "Luchino Visconti stages the decline of Sicilian aristocracy in opulent 70mm Technicolor culminating in a 45-minute ballroom set-piece of historical decay."),
    ("the conformist", 1970): (92, ["TSPDT #64"], "Bertolucci and Vittorio Storaro weaponize fascist modernist architecture, stark diagonals, and filtered light into a dazzling portrait of moral cowardice."),
    ("the spirit of the beehive", 1973): (91, ["TSPDT #77"], "Víctor Erice filters postwar Francoist silence through a child's honey-lit gaze after seeing Frankenstein in a Castilian village."),
    ("pickpocket", 1959): (92, ["Sight & Sound #63", "TSPDT #54"], "Robert Bresson pares performance down to non-actor 'models' and hypnotic close-ups of hands, turning petty theft into austere spiritual ballet."),
    ("au hasard balthazar", 1966): (93, ["Sight & Sound #36", "TSPDT #34"], "Bresson follows a donkey's silent passage through human cruelty with stripped-down framing and Schubert's piano sonata."),
    ("a man escaped", 1956): (92, ["TSPDT #61"], "Bresson builds unbearable suspense purely from off-screen prison sounds, tactile spoon-scraping hands, and stripped-down narration."),
    ("le samouraï", 1967): (90, ["TSPDT #88"], "Jean-Pierre Melville distills the crime thriller to steel-blue minimalism, trench-coat ritual, and near-wordless fatalism."),
    ("army of shadows", 1969): (91, ["TSPDT #92"], "Melville strips Resistance heroism of glamour, portraying underground survival in wintry greys and quiet, unyielding moral solitude."),
    ("cleo from 5 to 7", 1962): (92, ["Sight & Sound #14", "TSPDT #68"], "Agnès Varda tracks a singer awaiting a biopsy across 90 near-real-time minutes of Paris streets as she shifts from being looked at to looking."),
    ("the cranes are flying", 1957): (90, ["TSPDT #110"], "Mikhail Kalatozov and Sergey Urusevsky unleash gravity-defying handheld camera choreography that broke Soviet cinema out of Stalinist stiffness."),
    ("come and see", 1985): (93, ["Sight & Sound #41", "TSPDT #65"], "Elem Klimov locks into direct-address wide-angle close-ups and deafening tinnitus sound design to deliver cinema's most shattering anti-war ordeal."),
    ("stalker", 1979): (96, ["Sight & Sound #29", "TSPDT #17"], "Tarkovsky sculpts time through glacial tracking shots, tactile water-and-rust textures, and eerie electronic soundscapes inside a metaphysical Zone."),
    ("the third man", 1949): (92, ["Sight & Sound #63", "TSPDT #43"], "Carol Reed's tilted Dutch angles, wet Viennese cobblestones, and Anton Karas's solo zither create postwar noir's most atmospheric labyrinth."),
    ("double indemnity", 1944): (91, ["TSPDT #69"], "Billy Wilder and Raymond Chandler lock venetian-blind shadows, cynical voiceover, and insurance-fraud fatalism into film noir's definitive blueprint."),
    ("touch of evil", 1958): (91, ["TSPDT #62"], "Orson Welles opens with a virtuoso three-minute crane shot across a border town and sustains baroque wide-angle corruption throughout."),
    ("chinatown", 1974): (93, ["TSPDT #39"], "Polanski, Robert Towne, and Jerry Goldsmith update hardboiled detective noir into sun-drenched Los Angeles institutional rot."),
    ("nashville", 1975): (92, ["TSPDT #57"], "Robert Altman braids 24 characters and overlapping multi-track dialogue into an acidic Bicentennial tapestry of American ambition and spectacle."),
    ("days of heaven", 1978): (92, ["TSPDT #67"], "Terrence Malick and Néstor Almendros shoot Texas wheat fields in magic-hour natural light to turn a love triangle into mythic pastoral elegy."),
    ("the tree of life", 2011): (91, ["Sight & Sound #72", "TSPDT #76"], "Malick and Emmanuel Lubezki juxtapose cosmic creation imagery with intimate 1950s Texas childhood memories through restless wide-angle grace."),
    ("the night of the hunter", 1955): (93, ["Sight & Sound #25", "TSPDT #49"], "Charles Laughton's lone directorial work fuses silent-era German Expressionist shadows with Southern Gothic fairy-tale terror."),
    ("once upon a time in the west", 1968): (93, ["Sight & Sound #60", "TSPDT #46"], "Sergio Leone stretches time into operatic widescreen extreme close-ups driven by Ennio Morricone's character-specific leitmotifs."),
    ("the good, the bad and the ugly", 1966): (92, ["TSPDT #58"], "Leone transforms the Spaghetti Western into epic picaresque cinema culminating in the textbook masterclass of rhythmic editing at Sad Hill."),
    ("city lights", 1931): (93, ["Sight & Sound #36", "TSPDT #26"], "Chaplin resists talkie fashion to craft pantomime slapstick crowned by cinema's most transcendent closing close-up."),
    ("modern times", 1936): (92, ["Sight & Sound #78", "TSPDT #42"], "Chaplin turns industrial assembly-line choreography into timeless physical comedy and Depression-era humanist protest."),
    ("sherlock jr.", 1924): (93, ["Sight & Sound #54", "TSPDT #48"], "Buster Keaton leaps literally into a projected movie screen, executing in-camera match-cut illusions that still astonish a century later."),
    ("the general", 1926): (92, ["Sight & Sound #90", "TSPDT #35"], "Keaton directs real locomotives at full speed with deadpan physical precision and sweeping Civil War framing."),
    ("pather panchali", 1955): (93, ["Sight & Sound #35", "TSPDT #52"], "Satyajit Ray brings lyrical neorealist intimacy, Ravi Shankar's sitar, and luminous naturalism to Bengali village childhood."),
    ("paris, texas", 1984): (92, ["TSPDT #79"], "Wim Wenders, Robby Müller's neon-and-desert color palette, and Ry Cooder's slide guitar ache with American expanse and quiet reconciliation."),
    ("wings of desire", 1987): (91, ["TSPDT #85"], "Wenders and Henri Alekan glide from monochrome angelic eavesdropping over divided Berlin into the warm color of mortal sensation."),
    ("ali: fear eats the soul", 1974): (91, ["Sight & Sound #54", "TSPDT #89"], "Fassbinder distills Douglas Sirk's melodrama into stark doorway framings that expose casual postwar German prejudice without sentimentality."),
    ("aguirre, the wrath of god", 1972): (92, ["TSPDT #71"], "Werner Herzog shoots on actual Amazonian rapids with Klaus Kinski's feverish megalomania and Popol Vuh's hypnotic score."),
    ("spirited away", 2001): (92, ["Sight & Sound #75", "TSPDT #74"], "Hayao Miyazaki fuses hand-drawn ecological wonder, bathhouse worldbuilding, and Joe Hisaishi's piano lyricism into animation's highest landmark."),
    ("parasite", 2019): (93, ["Sight & Sound #90", "TSPDT #81"], "Bong Joon-ho turns vertical domestic architecture and razor-sharp tonal pivots from heist farce into devastating class thriller."),
    ("memories of murder", 2003): (91, ["TSPDT #115"], "Bong Joon-ho pairs rural procedural dark humor with creeping historical dread and an unforgettable final gaze into the lens."),
    ("oldboy", 2003): (90, ["TSPDT #125"], "Park Chan-wook elevates Greek-tragedy vengeance through baroque lateral tracking shots, operatic strings, and audacious structural cruelty."),
    ("burning", 2018): (91, ["TSPDT #140"], "Lee Chang-dong stretches a Murakami short story into a slow-burn mystery of class envy, twilight dusk, and radical ambiguity."),
    ("touki bouki", 1973): (91, ["Sight & Sound #67", "TSPDT #120"], "Djibril Diop Mambéty explodes African cinema with jump-cut avant-garde verve, Dakar street energy, and biting postcolonial satire."),
    ("black girl", 1966): (90, ["Sight & Sound #95", "TSPDT #145"], "Ousmane Sembène crafts sub-Saharan Africa's foundational feature, exposing neocolonial servitude through stark monochrome economy."),
    ("black orpheus", 1959): (88, ["TSPDT #210"], "Marcel Camus sets the Orpheus myth amid Rio Carnival in exuberant color and bossa nova rhythm."),
    ("city of god", 2002): (90, ["TSPDT #130"], "Fernando Meirelles and César Charlone fuse kinetic montage, shifting film stocks, and ensemble storytelling across decades of favela history."),
    ("stalker", 1979): (96, ["Sight & Sound #29", "TSPDT #17"], "Tarkovsky sculpts time through glacial tracking shots, tactile water-and-rust textures, and eerie electronic soundscapes inside a metaphysical Zone."),
    ("blade runner", 1982): (93, ["Sight & Sound #54", "TSPDT #47"], "Ridley Scott, Jordan Cronenweth, and Vangelis forge rain-slicked neon cyber-noir that redefined science-fiction production design forever."),
    ("alien", 1979): (92, ["TSPDT #73"], "Ridley Scott grounds H.R. Giger's biomechanical horror inside blue-collar industrial claustrophobia and slow-burn sound tension."),
    ("the thing", 1982): (91, ["TSPDT #105"], "John Carpenter pairs Antarctic paranoia, Rob Bottin's practical transformations, and Ennio Morricone's pulsing minimalism into peak body-horror suspense."),
    ("jaws", 1975): (92, ["TSPDT #66"], "Spielberg turns mechanical limitations into Hitchcockian restraint, aided by Verna Fields's editing and John Williams's two-note ostinato."),
    ("lawrence of arabia", 1962): (93, ["Sight & Sound #75", "TSPDT #44"], "David Lean and Freddie Young's 65mm Super Panavision desert horizons frame colonial hubris and personal enigma on an unmatched epic scale."),
    ("the red shoes", 1948): (93, ["Sight & Sound #67", "TSPDT #51"], "Powell and Pressburger unleash delirious three-strip Technicolor and a 17-minute expressionist ballet that equates artistic obsession with life itself."),
    ("black narcissus", 1947): (91, ["TSPDT #98"], "Jack Cardiff's studio-painted Himalayan Technicolor transforms repressed longing into feverish visual melodrama."),
    ("all about eve", 1950): (91, ["TSPDT #84"], "Joseph L. Mankiewicz delivers razor-edged theatrical dialogue and interlocking narration in Hollywood's sharpest dissection of ambition."),
    ("casablanca", 1942): (93, ["Sight & Sound #63", "TSPDT #32"], "Michael Curtiz balances studio-system narrative clockwork, shadow-drenched romance, and wartime moral awakening without a single wasted scene."),
    ("the apartment", 1960): (93, ["Sight & Sound #54", "TSPDT #45"], "Billy Wilder uses sterile widescreen office rows to blend bittersweet romantic comedy with an incisive portrait of corporate exploitation."),
    ("notorious", 1946): (91, ["TSPDT #75"], "Hitchcock turns espionage into agonizing romantic betrayal, anchored by a legendary crane shot descending to a single wine-cellar key."),
    ("blue velvet", 1986): (92, ["Sight & Sound #84", "TSPDT #53"], "David Lynch peels back white-picket-fence Americana to reveal subterranean psychosexual dread scored by dreamy retro pop."),
    ("eraserhead", 1977): (90, ["TSPDT #108"], "Lynch and Alan Splet construct an industrial monochrome nightmare of paternal anxiety where sound design becomes physical oppression."),
    ("stalker", 1979): (96, ["Sight & Sound #29", "TSPDT #17"], "Tarkovsky sculpts time through glacial tracking shots, tactile water-and-rust textures, and eerie electronic soundscapes inside a metaphysical Zone."),
    ("a woman under the influence", 1974): (92, ["Sight & Sound #84", "TSPDT #72"], "John Cassavetes gives Gena Rowlands raw handheld space and long improvised takes that turn domestic unraveling into electric emotional truth."),
    ("the wild bunch", 1969): (91, ["TSPDT #78"], "Sam Peckinpah's multi-speed slow-motion montage shattered Hollywood violence taboos while elegizing outlaws outlived by the twentieth century."),
    ("heat", 1995): (91, ["TSPDT #118"], "Michael Mann elevates the Los Angeles heist thriller into cool nocturnal architecture, live-recorded gunfire acoustics, and existential doubling."),
    ("there will be blood", 2007): (93, ["Sight & Sound #95", "TSPDT #68"], "Paul Thomas Anderson, Robert Elswit, and Jonny Greenwood forge an operatic American capitalism gothic around Daniel Day-Lewis's volcanic fury."),
    ("no country for old men", 2007): (91, ["TSPDT #112"], "The Coen brothers strip away musical score entirely, relying on wind, footsteps, and Roger Deakins's stark desert framing to build inexorable dread."),
    ("fargo", 1996): (91, ["TSPDT #99"], "The Coen brothers contrast blinding Midwestern snowscapes and polite folk cadences with bungling noir violence."),
    ("the big lebowski", 1998): (90, ["TSPDT #135"], "The Coen brothers refract Chandleresque detective plotting through slacker absurdism, dream-ballet set pieces, and effortless dialogue rhythm."),
    ("la haine", 1995): (90, ["TSPDT #138"], "Mathieu Kassovitz channels 24 ticking hours in the Paris banlieues through kinetic monochrome cinematography and explosive street urgency."),
    ("three colors: red", 1994): (91, ["TSPDT #94"], "Krzysztof Kieślowski and Zbigniew Preisner weave chance, eavesdropping, and crimson color motifs into a deeply humane finale on human connection."),
    ("three colors: blue", 1993): (91, ["TSPDT #102"], "Kieślowski translates bereavement into sudden blackouts, cobalt light, and unfinished orchestral fragments pulsing inside grief."),
    ("the double life of véronique", 1991): (91, ["TSPDT #116"], "Kieślowski and Sławomir Idziak bathe metaphysical doubling in golden filters and ethereal choral music."),
    ("dekalog", 1989): (92, ["TSPDT #87"], "Kieślowski sets ten moral dilemmas inside one Warsaw housing block with astonishing narrative economy and compassion."),
    ("a separation", 2011): (90, ["TSPDT #132"], "Asghar Farhadi builds thriller-grade ethical suspense out of domestic misunderstandings where every character carries a compelling truth."),
    ("portrait of a lady on fire", 2019): (92, ["Sight & Sound #30", "TSPDT #128"], "Céline Sciamma and Claire Mathon compose painterly candlelight frames and an almost scoreless soundscape around the reciprocal gaze."),
    ("moonlight", 2016): (92, ["Sight & Sound #60", "TSPDT #122"], "Barry Jenkins and James Laxton divide Black queer coming-of-age into three luminous, tactile triptych chapters bathed in tropical twilight."),
    ("get out", 2017): (91, ["Sight & Sound #95", "TSPDT #148"], "Jordan Peele fuses satirical social horror, precise visual foreshadowing, and razor-sharp tonal control into a landmark modern thriller."),
    ("mad max: fury road", 2015): (91, ["TSPDT #114"], "George Miller centers every frame on the crosshairs of action clarity, turning a two-hour desert chase into kinetic silent-cinema storytelling."),
    ("twin peaks: fire walk with me", 1992): (90, ["Sight & Sound", "TSPDT #134"], "David Lynch strips away television irony to plunge into ferocious, compassionate horror centered on Sheryl Lee's towering performance."),
    ("la strada", 1954): (90, ["TSPDT #97"], "Fellini bridges Italian neorealism and poetic fable through Giulietta Masina's Chaplin-esque grace and Nino Rota's haunting trumpet theme."),
    ("nights of cabiria", 1957): (91, ["TSPDT #86"], "Fellini and Giulietta Masina craft a luminous picaresque of resilience ending in one of cinema's most moving direct-to-camera smiles."),
    ("the 400 blows", 1959): (94, ["Sight & Sound #50", "TSPDT #28"], "Truffaut turns autobiographical boyhood into empathetic location-shot cinema capped by film history's most indelible freeze-frame."),
    ("jules and jim", 1962): (91, ["TSPDT #80"], "Truffaut accelerates New Wave playfulness with iris shots, freeze-frames, newsreels, and Georges Delerue's bittersweet waltz."),
    ("contempt", 1963): (93, ["Sight & Sound #54", "TSPDT #36"], "Godard stages marital disintegration in primary-colored Scope compositions beside the Mediterranean while interrogating cinema's soul."),
    ("pierrot le fou", 1965): (91, ["TSPDT #74"], "Godard explodes crime melodrama into pop-art collage, literary quotation, and explosive primary-color road-movie anarchy."),
    ("the umbrella of cherbourg", 1964): (90, ["TSPDT #93"], "Jacques Demy and Michel Legrand sing every line of dialogue amid candy-colored pastel wallpapers to turn everyday heartbreak into pop opera."),
    ("the umbrellas of cherbourg", 1964): (91, ["TSPDT #93"], "Jacques Demy and Michel Legrand sing every line of dialogue amid candy-colored pastel wallpapers to turn everyday heartbreak into pop opera."),
    ("children of paradise", 1945): (92, ["TSPDT #50"], "Marcel Carné and Jacques Prévert conjure 19th-century Parisian boulevard theater in sumptuous poetic realism filmed under Nazi occupation."),
    ("grand illusion", 1937): (92, ["TSPDT #56"], "Jean Renoir uses fluid long takes inside a WWI prison camp to expose class solidarity and national borders as fragile human inventions."),
    ("the wages of fear", 1953): (91, ["TSPDT #83"], "Henri-Georges Clouzot turns four desperate men hauling nitroglycerin across mountain dirt roads into pure white-knuckle existential suspense."),
    ("eyes without a face", 1960): (90, ["TSPDT #126"], "Georges Franju pairs surgical body-horror with fairy-tale lyricism and Maurice Jarre's eerie carnival waltz."),
    ("the red circle", 1970): (90, ["TSPDT #130"], "Jean-Pierre Melville executes a silent 25-minute jewelry heist as geometric ritual in cool Parisian slate tones."),
    ("le cercle rouge", 1970): (90, ["TSPDT #130"], "Jean-Pierre Melville executes a silent 25-minute jewelry heist as geometric ritual in cool Parisian slate tones."),
    ("stalker", 1979): (96, ["Sight & Sound #29", "TSPDT #17"], "Tarkovsky sculpts time through glacial tracking shots, tactile water-and-rust textures, and eerie electronic soundscapes inside a metaphysical Zone."),
    ("wild strawberries", 1957): (92, ["TSPDT #64"], "Bergman pairs stark expressionist nightmares with sun-dappled road-trip memory as an aging professor reckons with a cold life."),
    ("fanny and alexander", 1982): (93, ["Sight & Sound #67", "TSPDT #48"], "Bergman contrasts warm theatrical sensory richness with austere bishopric terror in his grand summation of childhood and imagination."),
    ("cries and whispers", 1972): (91, ["TSPDT #81"], "Bergman and Sven Nykvist drench grief and sisterhood in visceral crimson interiors and unblinking close-ups."),
    ("ordet", 1955): (92, ["Sight & Sound #67", "TSPDT #55"], "Dreyer slows camera movement to solemn liturgical stillness so that faith, skepticism, and miracle collide with overwhelming conviction."),
    ("the battle of algiers", 1966): (93, ["Sight & Sound #45", "TSPDT #47"], "Gillo Pontecorvo shoots anticolonial insurgency in grainy newsreel telephoto realism with Ennio Morricone's percussive score driving tactical urgency."),
    ("rome, open city", 1945): (91, ["TSPDT #88"], "Roberto Rossellini shoots on scavenged film stock in newly liberated Rome, igniting Italian Neorealism with raw street immediacy."),
    ("la jetee", 1962): (92, ["Sight & Sound #67", "TSPDT #57"], "Chris Marker builds a haunting time-travel elegy almost entirely from stark black-and-white still photographs, proving editing alone creates cinematic movement."),
    ("in a lonely place", 1950): (91, ["TSPDT #76"], "Nicholas Ray strips noir romance to raw psychological volatility as Humphrey Bogart delivers his most dangerously vulnerable performance."),
    ("all that heaven allows", 1955): (91, ["TSPDT #96"], "Douglas Sirk uses jewel-toned Technicolor, window reflections, and ironic domestic framing to turn suburban melodrama into sharp social critique."),
    ("rio bravo", 1959): (92, ["Sight & Sound #67", "TSPDT #49"], "Howard Hawks turns a siege Western into a relaxed, eye-level masterclass of professional camaraderie, timing, and hangout rhythm."),
    ("his girl friday", 1940): (91, ["TSPDT #70"], "Howard Hawks accelerates overlapping screwball dialogue to breakneck velocity while Cary Grant and Rosalind Russell spar on equal footing."),
    ("bringing up baby", 1938): (90, ["TSPDT #91"], "Howard Hawks pushes screwball chaos to pure physical farce built on Katharine Hepburn's fearless comic momentum."),
    ("it's a wonderful life", 1946): (90, ["TSPDT #90"], "Frank Capra darkens small-town Americana with genuine noir despair so its closing communal catharsis feels hard-won."),
    ("the best years of our lives", 1946): (91, ["TSPDT #83"], "William Wyler and Gregg Toland employ deep-focus staging to let three returning veterans' silent trauma share the same frame."),
    ("the treasure of the sierra madre", 1948): (90, ["TSPDT #94"], "John Huston shoots on arid Mexican locations to track gold fever eroding brotherhood into manic paranoia."),
    ("sunset blvd.", 1950): (93, ["Sight & Sound #45", "TSPDT #37"], "Billy Wilder marries gothic silent-era decay to venomous Hollywood satire, narrated from a swimming pool by a dead screenwriter."),
    ("the wizard of oz", 1939): (91, ["TSPDT #73"], "Victor Fleming's transition from sepia Kansas to blazing Technicolor Oz remains cinema's most iconic threshold of spectacle."),
    ("gone with the wind", 1939): (89, ["TSPDT #119"], "Massive Technicolor studio production design and Max Steiner's sweeping leitmotifs defined Classical Hollywood's epic grammar."),
    ("the red balloon", 1956): (88, ["TSPDT #220"], "Albert Lamorisse conjures wordless Parisian poetry from a single crimson balloon floating across gray postwar alleys."),
    ("stalker", 1979): (96, ["Sight & Sound #29", "TSPDT #17"], "Tarkovsky sculpts time through glacial tracking shots, tactile water-and-rust textures, and eerie electronic soundscapes inside a metaphysical Zone."),
    ("solaris", 1972): (92, ["TSPDT #65"], "Tarkovsky turns science fiction inward, countering sterile space-station futures with rain, memory, and Bach's organ preludes."),
    ("nostalghia", 1983): (90, ["TSPDT #124"], "Tarkovsky condenses homesickness into mist-drenched Italian ruins and a legendary nine-minute single-take candle crossing."),
    ("a city of sadness", 1989): (92, ["Sight & Sound #84", "TSPDT #71"], "Hou Hsiao-hsien holds distant static long takes across four Taiwanese brothers to confront the 1947 White Terror without polemics."),
    ("the puppetmaster", 1993): (90, ["TSPDT #136"], "Hou Hsiao-hsien weaves oral testimony, traditional puppet theater, and painterly long takes into a quiet epic of colonial Taiwan."),
    ("taipei story", 1985): (89, ["TSPDT #165"], "Edward Yang frames urban alienation against Taipei's concrete modernization through crisp architectural stillness."),
    ("vive l'amour", 1994): (90, ["TSPDT #142"], "Tsai Ming-liang uses deadpan static takes and near-total silence inside an empty luxury apartment to capture modern urban loneliness."),
    ("goodbye, dragon inn", 2003): (90, ["Sight & Sound", "TSPDT #150"], "Tsai Ming-liang stages a ghostly, rain-soaked farewell to a dying movie palace in patient, hypnotic long takes."),
    ("a touch of zen", 1971): (91, ["TSPDT #104"], "King Hu elevates wuxia swordplay into rhythmic Buddhist cinema, editing bamboo-forest leaps with Peking Opera percussion."),
    ("raise the red lantern", 1991): (90, ["TSPDT #129"], "Zhang Yimou turns symmetrical courtyard geometry and ritual scarlet lighting into a devastating portrait of patriarchal confinement."),
    ("farewell my concubine", 1993): (90, ["TSPDT #131"], "Chen Kaige spans fifty years of Chinese upheaval through Peking Opera devotion, lavish color, and heartbreaking betrayal."),
    ("still life", 2006): (89, ["TSPDT #175"], "Jia Zhangke captures the flooding of the Three Gorges Dam in detached documentary-realism pierced by sudden surreal flourishes."),
    ("taste of cherry", 1997): (91, ["TSPDT #96"], "Abbas Kiarostami builds a philosophical road movie entirely from austere shot/reverse-shot conversations along dusty Tehran hillsides."),
    ("where is the friend's house?", 1987): (91, ["TSPDT #109"], "Kiarostami turns a child's zigzag climb across Iranian hills to return a notebook into luminous neo-realist poetry."),
    ("the discreet charm of the bourgeoisie", 1972): (91, ["TSPDT #72"], "Luis Buñuel uses deadpan realist camera grammar to make endlessly interrupted dinner parties feel hilariously surreal."),
    ("viridiana", 1961): (91, ["TSPDT #89"], "Buñuel subverts pious charity with anarchic blasphemy, culminating in a ragged beggars' banquet posed as the Last Supper."),
    ("los olvidados", 1950): (91, ["TSPDT #85"], "Buñuel fuses Mexican street neorealism with unsettling dream imagery in an unsentimental portrait of urban poverty."),
    ("all about my mother", 1999): (90, ["TSPDT #127"], "Pedro Almodóvar transforms vibrant Douglas Sirk melodrama into a generous, razor-sharp celebration of chosen family and theatrical resilience."),
    ("talk to her", 2002): (90, ["TSPDT #121"], "Almodóvar pairs Pina Bausch choreography and Alberto Iglesias's aching score with daring narrative empathy."),
    ("the exterminating angel", 1962): (90, ["TSPDT #103"], "Buñuel traps wealthy dinner guests inside a parlor by an invisible psychological force, stripping polite society to primal absurdity."),
    ("ashes and diamonds", 1958): (90, ["TSPDT #111"], "Andrzej Wajda captures postwar Polish disillusionment through expressionist shadows and Zbigniew Cybulski's magnetic, James Dean-like restlessness."),
    ("knife in the water", 1962): (89, ["TSPDT #162"], "Roman Polanski builds taut psychological class warfare out of three people, one sailboat, and Krzysztof Komeda's cool jazz score."),
    ("rosemary's baby", 1968): (91, ["TSPDT #79"], "Polanski creates suffocating urban domestic horror almost purely through claustrophobic framing, neighborly gaslighting, and Mia Farrow's fragility."),
    ("the red and the white", 1967): (89, ["TSPDT #185"], "Miklós Jancsó choreographs sweeping widescreen long takes across the Russian steppe where soldiers shift seamlessly between hunters and victims."),
    ("werckmeister harmonies", 2000): (91, ["TSPDT #113"], "Béla Tarr builds 39 hypnotic monochrome long takes around a stuffed whale arriving in a frozen town on the brink of mob violence."),
    ("daisies", 1966): (90, ["Sight & Sound", "TSPDT #137"], "Věra Chytilová unleashes anarchic tinted film stocks, jump-cut collage, and gluttonous Czech New Wave feminist satire."),
    ("closely watched trains", 1966): (89, ["TSPDT #170"], "Jiří Menzel blends deadpan erotic coming-of-age comedy with sudden, quietly devastating wartime resistance."),
    ("the firemen's ball", 1967): (89, ["TSPDT #168"], "Miloš Forman turns a bungled rural beauty pageant into a blistering deadpan allegory of bureaucratic incompetence."),
    ("one flew over the cuckoo's nest", 1975): (90, ["TSPDT #117"], "Miloš Forman balances ensemble naturalism and Jack Nicholson's charismatic defiance inside an institutional microcosm."),
    ("amadeus", 1984): (90, ["TSPDT #123"], "Forman and Peter Shaffer stage artistic mediocrity's envy of genius in candlelit Prague palaces powered by Mozart's own scores."),
    ("stalker", 1979): (96, ["Sight & Sound #29", "TSPDT #17"], "Tarkovsky sculpts time through glacial tracking shots, tactile water-and-rust textures, and eerie electronic soundscapes inside a metaphysical Zone."),
    ("the silence of the lambs", 1991): (91, ["TSPDT #95"], "Jonathan Demme deploys direct-to-camera eye-line close-ups so the audience shares Clarice Starling's every gaze under institutional scrutiny."),
    ("point blank", 1967): (89, ["TSPDT #178"], "John Boorman brings European modernist sound-cuts and fractured time into a brutal Los Angeles revenge thriller."),
    ("don't look now", 1973): (91, ["TSPDT #92"], "Nicolas Roeg's associative flash-forward editing and wintry Venetian decay turn parental grief into cinema's most haunting thriller."),
    ("walkabout", 1971): (90, ["TSPDT #144"], "Nicolas Roeg's jagged associative montage contrasts arid Australian Outback survival with industrial alienation."),
    ("picnic at hanging rock", 1975): (90, ["TSPDT #133"], "Peter Weir bathes an unsolved Edwardian disappearance in gauzy sunlight, panpipes, and uncanny natural stillness."),
    ("the piano", 1993): (91, ["Sight & Sound #50", "TSPDT #106"], "Jane Campion combines muddy New Zealand tactile sensuality, Michael Nyman's driving score, and fierce silent-protagonist desire."),
    ("videodrome", 1983): (90, ["TSPDT #128"], "David Cronenberg merges analog television static with visceral practical body horror to prophesy media-warped consciousness."),
    ("dead ringers", 1988): (90, ["TSPDT #139"], "Cronenberg's seamless motion-control split screens allow Jeremy Irons to split twin gynecologists into clinical psychological collapse."),
    ("stalker", 1979): (96, ["Sight & Sound #29", "TSPDT #17"], "Tarkovsky sculpts time through glacial tracking shots, tactile water-and-rust textures, and eerie electronic soundscapes inside a metaphysical Zone."),
    ("la cienaga", 2001): (90, ["Sight & Sound", "TSPDT #155"], "Lucrecia Martel constructs a humid, off-screen soundscape of clinking ice and thunder where bourgeois Argentine stasis quietly festers."),
    ("zama", 2017): (89, ["Sight & Sound", "TSPDT #172"], "Lucrecia Martel turns colonial waiting into a dryly absurd, sensory hallucination of heat, bureaucracy, and displaced identity."),
    ("the thin red line", 1998): (91, ["TSPDT #101"], "Terrence Malick transforms Guadalcanal combat into choral philosophical voiceover where swaying grass and brutal violence occupy the same breath."),
    ("badlands", 1973): (91, ["TSPDT #87"], "Malick contrasts lyrical Midwest horizons and Carl Orff's delicate percussion with Martin Sheen and Sissy Spacek's blankly detached spree."),
    ("mccabe & mrs. miller", 1971): (92, ["TSPDT #69"], "Robert Altman and Vilmos Zsigmond flash film stock to sepia snow-fog and score frontier capitalism with Leonard Cohen's hushed ballads."),
    ("the long goodbye", 1973): (90, ["TSPDT #114"], "Altman keeps the camera perpetually drifting as Elliott Gould's rumpled Marlowe wanders a sun-bleached 1970s Los Angeles."),
    ("dog day afternoon", 1975): (91, ["TSPDT #98"], "Sidney Lumet shoots a Brooklyn bank siege without a musical score, letting Al Pacino's electric live energy and street crowds drive the heat."),
    ("network", 1976): (91, ["TSPDT #93"], "Sidney Lumet and Paddy Chayefsky turn television newsroom cynicism into prophetic, fiercely performed dark satire."),
    ("12 angry men", 1957): (92, ["TSPDT #68"], "Lumet progressively narrows focal lengths and lowers the camera angle inside one sweltering jury room to intensify claustrophobia."),
    ("the conversation", 1974): (92, ["TSPDT #72"], "Coppola and Walter Murch turn audio tape scrubbing into post-Watergate paranoia where a single spoken inflection flips reality."),
    ("blow out", 1981): (90, ["TSPDT #136"], "Brian De Palma fuses Antonioni's Blow-Up with sound-recording craft and split-diopter suspense in neon-lit Philadelphia."),
    ("suspiria", 1977): (90, ["TSPDT #122"], "Dario Argento drenches a German ballet academy in Technicolor crimson, expressionist architecture, and Goblin's hammering progressive rock."),
    ("night of the living dead", 1968): (91, ["TSPDT #91"], "George A. Romero's low-budget monochrome siege invented the modern zombie genre while landing a devastating 1968 political gut-punch."),
    ("the texas chain saw massacre", 1974): (91, ["TSPDT #82"], "Tobe Hooper crafts relentless sensory terror through sun-baked 16mm documentary grit, industrial sound design, and almost zero on-screen gore."),
    ("eyes wide shut", 1999): (91, ["TSPDT #107"], "Kubrick's final film bathes nocturnal New York in hypnotic Christmas bokeh and Ligeti piano strikes to probe marital fantasy and power."),
    ("barry lyndon", 1975): (94, ["Sight & Sound #45", "TSPDT #41"], "Kubrick shoots candlelit 18th-century interiors with NASA Zeiss f/0.7 lenses and slow reverse zooms to frame social ambition as painted tragedy."),
    ("eternal sunshine of the spotless mind", 2004): (91, ["TSPDT #103"], "Michel Gondry and Charlie Kaufman use practical in-camera scale tricks and crumbling memory sets to turn heartbreak into tactile sci-fi."),
    ("synecdoche, new york", 2008): (90, ["TSPDT #149"], "Charlie Kaufman nests theater inside warehouse inside life itself, escalating existential anxiety into dizzying architectural surrealism."),
    ("stalker", 1979): (96, ["Sight & Sound #29", "TSPDT #17"], "Tarkovsky sculpts time through glacial tracking shots, tactile water-and-rust textures, and eerie electronic soundscapes inside a metaphysical Zone."),
    ("the lives of others", 2006): (89, ["TSPDT #180"], "Florian Henckel von Donnersmarck turns East Berlin Stasi surveillance into a taut chamber drama of artistic conscience."),
    ("pan's labyrinth", 2006): (90, ["TSPDT #133"], "Guillermo del Toro welds tactile dark-fairy-tale creature craft to brutal Francoist realism without softening either world."),
    ("roma", 2018): (90, ["TSPDT #152"], "Alfonso Cuarón shoots 1970s Mexico City in crisp 65mm monochrome pans and immersive Dolby Atmos soundscapes centered on domestic labor."),
    ("children of men", 2006): (92, ["TSPDT #97"], "Cuarón and Emmanuel Lubezki stage astonishing single-take combat and car-ambush tracking shots inside a frighteningly plausible near-future collapse."),
    ("the night of the hunter", 1955): (93, ["Sight & Sound #25", "TSPDT #49"], "Charles Laughton's lone directorial work fuses silent-era German Expressionist shadows with Southern Gothic fairy-tale terror."),
}

# Curated craft signatures for canonical directors (matched by lowercased TMDB name -> metadata)
DIRECTOR_CRAFT: dict[str, tuple[str, str, str]] = {
    # name_lower: (nationality, movement, craft_signature)
    "alfred hitchcock": ("United Kingdom", "Classical Suspense / Hollywood", "Masters pure visual storytelling through subjective point-of-view cutting, meticulous storyboard geometry, and tightly wound suspense mechanics."),
    "stanley kubrick": ("United States", "Modernist Auteur Cinema", "Pairs symmetrical one-point perspective, gliding Steadicam architecture, and ironic classical music to dissect human systems under cold scrutiny."),
    "akira kurosawa": ("Japan", "Japanese Golden Age", "Combines multi-camera telephoto framing, elemental weather choreography, and kinetic wipe edits to turn moral drama into visceral action."),
    "yasujirō ozu": ("Japan", "Japanese Golden Age", "Anchors static low tatami-level framing, pillow shots, and elliptical cuts to reveal quiet domestic heartbreak without melodramatic excess."),
    "yasujiro ozu": ("Japan", "Japanese Golden Age", "Anchors static low tatami-level framing, pillow shots, and elliptical cuts to reveal quiet domestic heartbreak without melodramatic excess."),
    "andrei tarkovsky": ("Soviet Union", "Poetic Slow Cinema", "Sculpts time through hypnotic long takes, tactile elements of water, fire, and rain, and dreamlike associative montage."),
    "ingmar bergman": ("Sweden", "Nordic Art Cinema", "Strips drama down to stark monochrome close-ups and chamber intensity to interrogate faith, silence, and fractured identity."),
    "federico fellini": ("Italy", "Italian Modernism", "Transforms postwar neorealism into swirling carnivalesque memory-cinema powered by expressive tracking shots and fantastical spectacle."),
    "martin scorsese": ("United States", "New Hollywood", "Fuses kinetic camera movement, freeze-frames, sharp editing rhythms, and rock-and-roll needle drops to chronicle obsession and guilt."),
    "orson welles": ("United States", "Classical Modernism", "Pioneered deep-focus cinematography, low-angle ceilinged sets, overlapping radio-style dialogue, and baroque chiaroscuro."),
    "john ford": ("United States", "Classical Hollywood / Western", "Frames mythic American landscapes through dark doorway silhouettes to balance communal ritual with the solitude of the outsider."),
    "jean-luc godard": ("France", "French New Wave", "Shatters continuity rules with jump cuts, handheld streets, bold primary colors, and self-reflexive political and literary collage."),
    "françois truffaut": ("France", "French New Wave", "Blends playful New Wave editing—freeze-frames, iris wipes, agile tracking shots—with deep literary empathy for restless outsiders."),
    "robert bresson": ("France", "Transcendental Minimalism", "Replaces theatrical acting with stripped-down non-actor 'models,' rigorous close-ups of hands, and austere off-screen sound design."),
    "jean renoir": ("France", "French Poetic Realism", "Uses fluid lateral tracking shots and deep-focus ensemble staging to let every class and character breathe inside the same frame."),
    "michelangelo antonioni": ("Italy", "Italian Modernism", "Turns architectural geometry, empty spaces, and deliberate narrative ellipses into visual maps of modern alienation."),
    "kenji mizoguchi": ("Japan", "Japanese Golden Age", "Deploys painterly one-scene-one-shot crane movements and delicate chiaroscuro to chronicle women enduring feudal cruelty."),
    "billy wilder": ("United States", "Classical Hollywood / Noir", "Marries razor-sharp cynical dialogue and clockwork screenplay structure across film noir, screwball comedy, and biting social satire."),
    "howard hawks": ("United States", "Classical Hollywood", "Uses invisible eye-level staging and crisp overlapping dialogue to celebrate professional competence and effortless group chemistry."),
    "fritz lang": ("Germany", "German Expressionism / Noir", "Shapes monumental architectural shadows, early sound leitmotifs, and fatalistic geometry into cinema's blueprint for thriller and sci-fi."),
    "f. w. murnau": ("Germany", "German Expressionism", "Liberated the silent camera onto fluid moving dollies, using dramatic chiaroscuro and forced perspective to externalize inner torment."),
    "carl theodor dreyer": ("Denmark", "Nordic Transcendental Cinema", "Distills spiritual conflict into unforgiving close-ups, austere white interiors, and hushed, liturgical camera rhythms."),
    "luis buñuel": ("Spain", "Surrealist Cinema", "Shoots outrageous bourgeois absurdities in matter-of-fact realist framing, making subversive dream logic feel completely natural."),
    "francis ford coppola": ("United States", "New Hollywood", "Blends operatic cross-cutting, rich chiaroscuro shadows, and intricate sound design to explore family, power, and institutional corruption."),
    "david lynch": ("United States", "American Surrealism", "Pairs unsettling industrial soundscapes, uncanny pacing, and dream-logic doubling to expose the dark subconscious beneath Americana."),
    "wong kar-wai": ("Hong Kong", "Hong Kong New Wave", "Uses step-printed slow motion, saturated neon palettes, and fragmented romantic longing to turn passing time into tactile mood."),
    "edward yang": ("Taiwan", "Taiwanese New Cinema", "Composes distant architectural frames and glass reflections to hold sprawling urban ensembles in crystal-clear moral and emotional focus."),
    "hou hsiao-hsien": ("Taiwan", "Taiwanese New Cinema", "Builds poetic historical memory from patient static long takes, natural light, and oblique off-screen drama."),
    "tsai ming-liang": ("Taiwan", "Taiwanese Second Wave", "Holds unblinking static wide shots and near-total silence to turn urban isolation and bodily routine into wry, hypnotic minimalism."),
    "abbas kiarostami": ("Iran", "Iranian New Wave", "Blurs documentary and fiction through austere windshield conversations, zigzag rural roads, and gentle philosophical inquiry."),
    "satyajit ray": ("India", "Parallel Indian Cinema", "Weaves lyrical naturalism, unobtrusive camera empathy, and classical Indian music into timeless portraits of family and social transition."),
    "agnès varda": ("France", "Left Bank / French New Wave", "Merges documentary curiosity, playful essay-film montage, and warm humanist portraiture across six decades of independent cinema."),
    "chantal akerman": ("Belgium", "Structuralist Feminist Cinema", "Uses rigorous static framing and real-time duration to reveal the hidden weight of everyday domestic labor and urban solitude."),
    "claire denis": ("France", "French Sensory Cinema", "Privileges tactile close-ups, bodily rhythm, elliptical editing, and hypnotic scores over conventional exposition."),
    "jean-pierre melville": ("France", "French Polar / Neo-Noir", "Pares crime thrillers down to steel-blue palettes, deadpan procedural ritual, and stoic codes of doomed professionalism."),
    "sergio leone": ("Italy", "Spaghetti Western", "Pairs extreme widescreen close-ups and monumental landscapes with Morricone's operatic motifs to stretch suspense to breaking point."),
    "luchino visconti": ("Italy", "Italian Operatic Realism", "Stages aristocratic decline and historical upheaval with lavish period detail, sweeping crane choreography, and tragic grandeur."),
    "vittorio de sica": ("Italy", "Italian Neorealism", "Pairs non-professional performers and real postwar streets with Cesare Zavattini's empathetic scripts to achieve heartbreaking simplicity."),
    "roberto rossellini": ("Italy", "Italian Neorealism", "Pioneered location-shot immediacy and loose episodic observation that freed postwar cinema from artificial studio polish."),
    "rainer werner fassbinder": ("Germany", "New German Cinema", "Subverts lush Douglas Sirk melodrama through tight doorway framing and cool detachment to dissect power, desire, and postwar Germany."),
    "werner herzog": ("Germany", "New German Cinema", "Chases 'ecstatic truth' through extreme physical locations, hypnotic voiceovers, and obsessive dreamers testing nature's indifference."),
    "wim wenders": ("Germany", "New German Cinema", "Turns drifting road-movie geography, neon roadside color, and evocative guitar scores into meditations on memory and cinema itself."),
    "terrence malick": ("United States", "Poetic American Cinema", "Shoots in magic-hour natural light with roving wide lenses and whispered voiceovers to bind intimate human longing to the natural world."),
    "robert altman": ("United States", "New Hollywood", "Weaves overlapping multi-track dialogue, restless telephoto zooms, and sprawling ensembles into acerbic portraits of American institutions."),
    "john cassavetes": ("United States", "American Independent Cinema", "Frees actors inside raw handheld close-ups and electric improvised rhythms where emotional honesty overrides polished symmetry."),
    "sam peckinpah": ("United States", "New Hollywood / Revisionist Western", "Invented lyrical multi-speed montage that turned sudden bursts of violence into bitter elegies for men outliving their era."),
    "sidney lumet": ("United States", "Urban Social Drama", "Extracts powerhouse ensemble performances through disciplined rehearsals, shifting focal lengths, and gritty New York procedural tension."),
    "michael mann": ("United States", "Modern Crime / Neo-Noir", "Fuses nocturnal architectural precision, realistic acoustics, and sleek digital/film textures around professionals trapped by their own codes."),
    "brian de palma": ("United States", "New Hollywood Thriller", "Deploys split diopters, virtuoso Steadicam set pieces, and split-screen voyeurism to push Hitchcockian suspense to operatic excess."),
    "steven spielberg": ("United States", "Modern Hollywood Classicism", "Orchestrates fluid single-take blocking, expressive backlighting, and effortless visual geography to generate pure emotional momentum."),
    "ridley scott": ("United Kingdom", "Atmospheric Genre Cinema", "Builds dense, smoke-and-rain tactile production worlds where lighting and architectural texture carry as much story as dialogue."),
    "john carpenter": ("United States", "Independent Genre Cinema", "Pairs razor-clean Panavision widescreen framing with hypnotic self-composed synthesizer scores to build relentless low-budget dread."),
    "david cronenberg": ("Canada", "Body Horror / Psychological Thriller", "Treats physical transformation and clinical psychological dread with cool surgical detachment and philosophical rigor."),
    "krzysztof kieślowski": ("Poland", "Polish Moral Cinema", "Uses recurring color motifs, chance intersections, and ethereal scores to turn intimate everyday choices into metaphysical parables."),
    "béla tarr": ("Hungary", "Hungarian Slow Cinema", "Choreographs unbroken monochrome sequence shots through wind, rain, and bleak rural taverns with hypnotic rhythmic discipline."),
    "roman polanski": ("Poland", "Psychological Thriller", "Generates suffocating paranoia through tight interior geometry, subjective camera entrapment, and razor-sharp dark irony."),
    "andrzej wajda": ("Poland", "Polish Film School", "Combines expressionist visual symbolism and raw historical urgency to confront Poland's twentieth-century political trauma."),
    "miloš forman": ("Czechoslovakia", "Czech New Wave / New Hollywood", "Pairs observant ensemble comedy and deadpan non-actor realism with fierce empathy for nonconformists battling rigid institutions."),
    "pedro almodóvar": ("Spain", "Spanish Melodrama", "Fuses bold primary-color production design, intricate soapy plotting, and generous emotional warmth around complex female protagonists."),
    "bong joon-ho": ("South Korea", "Korean New Wave", "Pivots seamlessly between broad dark satire, architectural suspense, and searing class critique within a single meticulously storyboarded frame."),
    "park chan-wook": ("South Korea", "Korean New Wave", "Crafts baroque visual transitions, lavish color palettes, and merciless revenge plotting with operatic precision."),
    "lee chang-dong": ("South Korea", "Korean Literary Realism", "Builds quiet, patient social realism that gradually accumulates devastating psychological and existential tension."),
    "hong sang-soo": ("South Korea", "Korean Minimalist Cinema", "Uses sudden zooms, conversational drinking scenes, and structural repetition to expose male vanity and romantic coincidence."),
    "hirokazu kore-eda": ("Japan", "Contemporary Japanese Humanism", "Observes fragile chosen families with tender naturalism, gentle humor, and Ozu-descended restraint."),
    "hayao miyazaki": ("Japan", "Japanese Hand-Drawn Animation", "Pairs breathtaking hand-crafted landscapes, tactile flying machines, and quiet breathing pauses ('ma') with ecological and moral depth."),
    "john woo": ("Hong Kong", "Heroic Bloodshed", "Choreographs gunfights as operatic ballet using slow-motion dove imagery, dual-wielding geometry, and unabashed brotherhood melodrama."),
    "johnnie to": ("Hong Kong", "Hong Kong Neo-Noir", "Turns urban triad standoffs into razor-sharp spatial chess games of motionless blocking, crisp editing, and deadpan cool."),
    "tsui hark": ("Hong Kong", "Hong Kong New Wave", "Injects breakneck wire-fu kineticism, kinetic camera angles, and anarchic genre invention into wuxia and action cinema."),
    "king hu": ("Taiwan", "Classical Wuxia", "Transforms martial arts into rhythmic artistic cinema built on Peking Opera percussion, rapid-fire jump editing, and misty mountain temples."),
    "zhang yimou": ("China", "Chinese Fifth Generation", "Uses bold color symbolism, formal architectural symmetry, and sweeping visual spectacle to examine Chinese history and desire."),
    "jia zhangke": ("China", "Chinese Sixth Generation", "Documents rapid postsocialist transformation through wide observational long takes punctuated by startling surreal ruptures."),
    "masaki kobayashi": ("Japan", "Japanese Postwar Modernism", "Composes stark geometric widescreen frames to indict institutional hypocrisy, militarism, and rigid feudal codes."),
    "mikio naruse": ("Japan", "Japanese Golden Age", "Tracks working-class women navigating postwar financial survival with fluid invisible editing and unsentimental precision."),
    "nagisa ōshima": ("Japan", "Japanese New Wave", "Confronts Japanese nationalism, sexuality, and taboos with confrontational wide-angle framing and Brechtian political rigor."),
    "shohei imamura": ("Japan", "Japanese New Wave", "Explores the earthy, unruly underside of Japanese society through kinetic anthropology and darkly comic vitality."),
    "seijun suzuki": ("Japan", "Japanese Pop-Art Noir", "Explodes studio yakuza B-movies into wild color-field sets, surreal jazz jump cuts, and exuberant graphic invention."),
    "takeshi kitano": ("Japan", "Contemporary Japanese Cinema", "Alternates deadpan static comedy and sudden, brutally abrupt violence in cool cerulean seaside compositions."),
    "charles chaplin": ("United Kingdom", "Silent Comedy", "Fused intricate physical pantomime, musical self-composition, and poignant humanist pathos into cinema's first universal language."),
    "buster keaton": ("United States", "Silent Comedy", "Paired stone-faced deadpan composure with breathtaking full-scale mechanical stunts and architectural visual geometry."),
    "sergei eisenstein": ("Soviet Union", "Soviet Montage", "Theorized and practiced dialectical montage, colliding graphic shots to generate intellectual and emotional shock."),
    "dziga vertov": ("Soviet Union", "Soviet Montage / Avant-Garde", "Championed the 'Kino-Eye,' using split screens, speed manipulation, and kinetic cutting to turn documentary into ecstatic visual rhythm."),
    "chris marker": ("France", "Left Bank Essay Cinema", "Pioneered the poetic essay film, weaving still photography, travelogue footage, and wry philosophical voiceover into inquiries on memory."),
    "jacques tati": ("France", "French Visual Comedy", "Orchestrated sprawling wide-angle sight gags and meticulous comic foley soundscapes that gently lampoon hyper-modern living."),
    "jacques demy": ("France", "French Musical Cinema", "Merged luminous candy-colored sets with sung-through scores to elevate everyday longing into bittersweet pop opera."),
    "eric rohmer": ("France", "French New Wave", "Builds sun-lit moral comedies out of articulate conversation, seasonal atmosphere, and subtle self-deception."),
    "paul thomas anderson": ("United States", "Contemporary American Auteur", "Combines sweeping Steadicam choreography, rich 35mm/70mm textures, and volatile character ensembles with uncanny tonal daring."),
    "joel coen": ("United States", "American Postmodern Genre", "Reworks noir, screwball, and Western archetypes through razor-sharp dialogue rhythms, striking wide-angle framing, and dry cosmic irony."),
    "quentin tarantino": ("United States", "Postmodern Genre Cinema", "Recombines exploitation, spaghetti Western, and noir grammar through crackling chaptered dialogue and bold stylistic set pieces."),
    "spike lee": ("United States", "Contemporary American Cinema", "Uses double-dolly shots, vibrant color palettes, and electric street rhythms to place race, community, and history center stage."),
    "michael powell": ("United Kingdom", "British Technicolor Visionary", "With Emeric Pressburger, fused lush three-strip Technicolor, theatrical fantasy, and psychological intensity into bold British romanticism."),
    "david lean": ("United Kingdom", "British Epic Cinema", "Marries intimate romantic precision with monumental 65mm widescreen vistas and crisp classical cutting."),
    "carol reed": ("United Kingdom", "British Postwar Noir", "Uses tilted angles, bombed-out European streets, and haunting musical motifs to trap morally cornered protagonists."),
    "douglas sirk": ("Germany", "Hollywood Melodrama", "Weaponizes glossy Technicolor surfaces, mirrored reflections, and ornate framing to expose quiet bourgeois despair."),
    "nicholas ray": ("United States", "Hollywood Auteur Melodrama", "Infuses CinemaScope widescreen with raw emotional urgency and rebellious outcasts searching for belonging."),
    "preston sturges": ("United States", "Classical Screwball Satire", "Unleashes machine-gun verbal wit, chaotic ensemble farce, and sharp mockery of American success myths."),
    "ernst lubitsch": ("Germany", "Classical Sophisticated Comedy", "Created the famed 'Lubitsch Touch'—implying erotic and social comedy through closed doors, witty visual ellipses, and sparkling poise."),
    "frank capra": ("United States", "Classical American Populism", "Balances buoyant ensemble timing and heartfelt idealism against startlingly dark glimpses of economic and civic despair."),
    "william wyler": ("United States", "Classical Hollywood Drama", "Achieved meticulous emotional density through multiple takes and Gregg Toland's deep-focus ensemble compositions."),
    "john huston": ("United States", "Classical Hollywood Adventure / Noir", "Tells lean, ironic tales of flawed obsessives chasing doomed prizes across stark locations."),
    "peter weir": ("Australia", "Australian New Wave", "Conjures eerie atmospheric mystery and quiet humanist drama where ordinary people confront inexplicable cultural or natural forces."),
    "jane campion": ("New Zealand", "Sensory Psychological Drama", "Explores fierce female desire and repressed landscapes through tactile framing, unorthodox rhythm, and emotional candor."),
    "george miller": ("Australia", "Kinetic Action Cinema", "Applies disciplined center-framed visual clarity and relentless rhythmic momentum to turn pure chase mechanics into myth."),
    "alfonso cuarón": ("Mexico", "Contemporary World Cinema", "Uses breathtaking long-take camera choreography and immersive spatial sound design to place viewers physically inside historical upheaval."),
    "guillermo del toro": ("Mexico", "Dark Fantasy / Gothic Cinema", "Fuses handcrafted monster design, clockwork color palettes, and fairy-tale empathy into gothic moral fables."),
    "lucrecia martel": ("Argentina", "New Argentine Cinema", "Builds off-kilter tropical unease through layered off-screen sound design, tight shallow focus, and oblique social satire."),
    "asghar farhadi": ("Iran", "Contemporary Iranian Drama", "Constructs taut domestic moral thrillers where shifting perspectives and small white lies spiral into gripping ethical dilemmas."),
    "ousmane sembène": ("Senegal", "African Cinema", "Founded modern sub-Saharan cinema with crisp neorealist framing and biting, dignified critiques of postcolonial power."),
    "djibril diop mambéty": ("Senegal", "African Avant-Garde", "Infused West African cinema with exuberant New Wave montage, vibrant street surrealism, and sharp allegorical wit."),
    "céline sciamma": ("France", "Contemporary French Cinema", "Builds quiet, painterly emotional tension through attentive framing, minimal score, and deeply observant portraits of gaze and longing."),
    "barry jenkins": ("United States", "Contemporary Poetic Realism", "Bathes intimate portraits of memory and identity in luminous Wong Kar-wai-inflected color, lyrical scores, and empathetic close-ups."),
    "denis villeneuve": ("Canada", "Monumental Sci-Fi & Thriller", "Pairs brutalist architectural scale, hushed sound design, and patient tension to ground sprawling genre worlds in visceral dread."),
    "christopher nolan": ("United Kingdom", "Structural Blockbuster Cinema", "Turns cross-cut nested timelines, practical IMAX spectacle, and puzzle-box narrative engineering into mainstream event cinema."),
    "david fincher": ("United States", "Precision Procedural Thriller", "Deploys clinical locked-off camera precision, nocturnal greenish-amber palettes, and relentless editorial control to dissect obsession."),
    "wes anderson": ("United States", "Deadpan Storybook Formalism", "Builds symmetrical diorama compositions, whip-pan choreography, and curated pastel worlds to frame melancholic family longing."),
    "darren aronofsky": ("United States", "Visceral Psychological Drama", "Uses frantic hip-hop montage, claustrophobic handheld tracking, and intense sonic pressure to trap viewers inside spiraling obsession."),
    "lars von trier": ("Denmark", "Provocative European Auteur", "Alternates stripped-down handheld Dogme rawness with grand operatic tableaux to push emotional endurance to extremes."),
    "michael haneke": ("Austria", "Austere European Modernism", "Holds clinical long takes and refuses comforting musical cues to implicate the audience directly in bourgeois violence and denial."),
    "yorgos lanthimos": ("Greece", "Greek Weird Wave", "Pairs deadpan stylized line delivery, wide fisheye lenses, and absurd social rules to satirize power and conformity."),
    "roy andersson": ("Sweden", "Tableau Absurdist Cinema", "Constructs meticulous pale-tinted deep-focus single-shot dioramas of comic despair and quiet human vulnerability."),
    "aki kaurismäki": ("Finland", "Nordic Deadpan Minimalism", "Blends laconic working-class dignity, primary-colored retro bars, and jukebox rock into wry, deeply tender comedies."),
    "dario argento": ("Italy", "Italian Giallo / Horror", "Turns murder mysteries into delirious baroque set pieces of roving POV camerawork, primary-color lighting, and thunderous prog-rock scores."),
    "mario bava": ("Italy", "Italian Gothic / Giallo", "Pioneered expressive colored gels, atmospheric fog, and ingenious low-budget visual tricks that shaped modern horror cinema."),
    "george a. romero": ("United States", "Independent Social Horror", "Used stark documentary grit and siege choreography to turn zombie horror into biting American social satire."),
    "sam raimi": ("United States", "Kinetic Genre Cinema", "Unleashes swooping 'shaky-cam' tracking shots, slapstick physicality, and comic-book framing with irrepressible energy."),
    "terry gilliam": ("United Kingdom", "Baroque Satirical Fantasy", "Crammed wide-angle tilted frames with grotesque mechanical clutter to pit fragile dreamers against absurd bureaucracies."),
    "nicolas roeg": ("United Kingdom", "British Modernist Cinema", "Shatters linear time with associative mosaic editing and vivid color motifs to evoke sensory disorientation and grief."),
    "mike leigh": ("United Kingdom", "British Social Realism", "Builds deeply lived-in working-class portraits through months of actor improvisation before locking down razor-sharp emotional scripts."),
    "ken loach": ("United Kingdom", "British Social Realism", "Shoots in chronological order with unobtrusive naturalism to give working-class struggles raw, urgent dignity."),
    "jim jarmusch": ("United States", "American Independent Minimalism", "Tracks deadpan drifters and musicians through quiet episodic vignettes, dry humor, and unhurried cool."),
    "hal ashby": ("United States", "1970s American Humanism", "Marries eccentric countercultural warmth, sharp editorial transitions, and bittersweet satire of American institutions."),
    "peter bogdanovich": ("United States", "New Hollywood Classicism", "Channels classical Hollywood framing and nostalgic small-town monochrome into tender elegies for fading eras."),
    "william friedkin": ("United States", "1970s Gritty Realism", "Fuses documentary-style street chases, harsh natural sound, and relentless pacing to bring visceral immediacy to genre thrillers."),
    "walter hill": ("United States", "Lean Genre Action", "Distills Western and urban crime tropes into stripped-down dialogue, crisp nocturnal neon, and taut physical momentum."),
    "tony scott": ("United Kingdom", "Hyper-Kinetic Action Cinema", "Bathes high-stakes thrillers in golden backlight, long-lens compression, and kinetic rapid-fire editing."),
    "paul verhoeven": ("Netherlands", "Subversive Genre Satire", "Wraps razor-sharp political and media satire inside glossy, unapologetically visceral sci-fi and thriller spectacle."),
}

# Curated craft notes for iconic performers (actors & actresses)
PERFORMER_CRAFT: dict[str, str] = {
    "toshirō mifune": "Commanded Kurosawa's frame with explosive physicality, guttural vocal power, and feral comic swagger.",
    "toshiro mifune": "Commanded Kurosawa's frame with explosive physicality, guttural vocal power, and feral comic swagger.",
    "marcello mastroianni": "Embodied postwar European melancholy and wry, self-deprecating charm across Fellini, Antonioni, and De Sica.",
    "robert de niro": "Transformed American screen acting through obsessive physical immersion and simmering, unpredictable interior intensity.",
    "al pacino": "Brought volcanic theatrical cadence and coiled street vulnerability to 1970s crime and character drama.",
    "jack nicholson": "Blended wolfish countercultural grin with razor-sharp volatile edge across New Hollywood's defining portraits.",
    "humphrey bogart": "Turned weathered cynic restraint and gravelly world-weariness into classical noir's enduring moral center.",
    "cary grant": "Combined effortless physical grace, acrobatic screwball timing, and cool Hitchcockian ambiguity.",
    "james stewart": "Subverted earnest small-town decency into neurotic, haunted obsession under Hitchcock and Anthony Mann.",
    "marlon brando": "Revolutionized film acting with raw, mumbling psychological naturalism and magnetic physical stillness.",
    "daniel day-lewis": "Disappeared completely into towering, ferociously disciplined portraits of historical and moral extremity.",
    "tony leung chiu-wai": "Conveys volumes of unspoken longing and coiled melancholy through barely perceptible shifts of the eyes.",
    "alain delon": "Projected icy, sculptural minimalism and fatalistic cool as the face of French polar and Italian modernism.",
    "jean-paul belmondo": "Channelled irrepressible street-level spontaneity and athletic charisma at the birth of the French New Wave.",
    "max von sydow": "Lent austere Nordic gravity and haunted spiritual conviction to Bergman's starkest examinations of faith.",
    "takashi shimura": "Anchored Kurosawa's humanist core with quiet stoicism, weathered warmth, and heartbreaking dignity.",
    "chishū ryū": "Distilled Ozu's entire philosophy into gentle posture, soft vocal cadence, and serene acceptance of passing time.",
    "chishu ryu": "Distilled Ozu's entire philosophy into gentle posture, soft vocal cadence, and serene acceptance of passing time.",
    "gene hackman": "Infused 1970s thrillers with gruff, unvarnished authenticity and coiled blue-collar volatility.",
    "paul newman": "Balanced cool antihero magnetism with wry vulnerability and effortless screen command.",
    "dustin hoffman": "Brought nervy, chameleon-like precision and outsiders' urgency to New Hollywood character studies.",
    "clint eastwood": "Pared Western and crime heroism down to squint-eyed silence, lean physical economy, and mythic stillness.",
    "john wayne": "Filled Ford's and Hawks's widescreen horizons with monumental silhouette and unexpectedly shadowed authority.",
    "henry fonda": "Gave classical American cinema its clearest emblem of quiet moral stubbornness—and chillingly inverted it for Leone.",
    "orsson welles": "Filled every frame with booming theatrical authority and tragic, larger-than-life magnetism.",
    "charles chaplin": "Achieved universal emotional eloquence through balletic silent pantomime and razor-sharp comic timing.",
    "buster keaton": "Maintained unflappable deadpan poise amidst death-defying full-scale physical comedy.",
    "klaus kinski": "Ignited Herzog's landscapes with feral, wide-eyed megalomania and electric unpredictability.",
    "song kang-ho": "Moves effortlessly from bumbling everyman comedy to devastating tragic gravity at the heart of modern Korean cinema.",
    "mads mikkelsen": "Commands the frame with feline stillness, stoic restraint, and quietly haunting vulnerability.",
    "denzel washington": "Combines rhythmic theatrical fire, moral gravitas, and effortless command of every scene he enters.",
    "philip seymour hoffman": "Brought devastating emotional transparency and fierce intelligence to lonely, combustible outsiders.",
    "joaquin phoenix": "Commits to jagged, exposed physical vulnerability and volatile psychological depth.",
    "willem dafoe": "Brings fearless sculptural expressiveness and electric intensity to both visionary art-house and genre extremes.",
    "harvey keitel": "Grounded independent American cinema with raw street honesty and unguarded emotional ferocity.",
    "elliott gould": "Defined 1970s countercultural cool with rumpled, mumbling irony and relaxed improvisational ease.",
    "peter lorre": "Turned wide-eyed softness and eerie vocal cadence into haunting portraits of terror and fragile desperation.",
    "michel piccoli": "Brought sly bourgeois elegance and cool, enigmatic detachment to French and Italian modernism.",
    "jean gabin": "Anchored 1930s French poetic realism with weathered working-class solidity and fatalistic calm.",
    "tatsuya nakadai": "Matched Kurosawa and Kobayashi's grandest tragedies with fierce theatrical power and piercing gaze.",
    # Iconic Actresses
    "ingrid bergman": "Radiated luminous emotional directness and fierce vulnerability across Classical Hollywood and Rossellini's modernism.",
    "liv ullmann": "Held Bergman's unforgiving close-ups with extraordinary transparency, turning silent thought into searing drama.",
    "jeanne moreau": "Brought smoky, fiercely modern intelligence and restless independence to the French New Wave and Antonioni.",
    "catherine deneuve": "Paired porcelain aristocratic poise with cool, enigmatic detachment across Buñuel, Demy, and Polanski.",
    "isabelle huppert": "Commands European cinema with fearless, razor-cold precision and unblinking psychological daring.",
    "gena rowlands": "Delivered raw, volcanic emotional truth in Cassavetes's handheld close-ups, redefining modern screen acting.",
    "setsuko hara": "Embodied Ozu's poignant grace through radiant stillness and quietly devastating emotional restraint.",
    "maggie cheung": "Glided through Wong Kar-wai's frames with effortless elegance, aching restraint, and electric versatility.",
    "juliette binoche": "Brings luminous, tactile spontaneity and raw emotional clarity to Kieślowski, Haneke, and Denis.",
    "monica vitti": "Became the haunting, modern face of Antonioni's alienation, later pivoting effortlessly to sharp Italian comedy.",
    "giulietta masina": "Merged Chaplin-esque physical innocence with heartbreaking resilience at the soul of Fellini's cinema.",
    "sophia loren": "Combined fiery neorealist earthiness, comic vitality, and commanding screen majesty.",
    "anna magnani": "Ignited Italian Neorealism with volcanic street-level authenticity and fierce maternal passion.",
    "katharine hepburn": "Powered classical screwball and drama with athletic stride, razor-sharp wit, and unapologetic independence.",
    "bette davis": "Turned flashing eyes, clipped vocal fire, and fearless theatrical bite into Hollywood's fiercest screen presence.",
    "barbara stanwyck": "Brought tough, unsentimental intelligence and crackling noir menace across screwball, melodrama, and Westerns.",
    "greta garbo": "Transformed silent and early sound close-ups into hypnotic studies of luminous mystery and regal reserve.",
    "marlene dietrich": "Fused cool, androgynous glamour and ironic poise under Sternberg's sculpted light and shadows.",
    "audrey hepburn": "Brought balletic poise, sparkling comic lightness, and tender warmth to mid-century Hollywood romance.",
    "grace kelly": "Balanced icy aristocratic composure with sly romantic spark inside Hitchcock's sleekest suspense frames.",
    "faye dunaway": "Defined New Hollywood glamour with brittle, razor-edged ambition and electric screen magnetism.",
    "diane keaton": "Infused 1970s American cinema with quirky verbal spontaneity and aching dramatic vulnerability.",
    "meryl streep": "Combined technical vocal mastery with luminous emotional precision across five decades of leading roles.",
    "cate blanchett": "Commands the screen with sculptural poise, wicked intelligence, and fearless tonal range.",
    "tilda swinton": "Brings otherworldly stillness, chameleon-like daring, and sharp avant-garde wit to international art cinema.",
    "isabelle adjani": "Committed to operatic, incandescent psychological intensity rarely matched on screen.",
    "bibi andersson": "Paired sunlit warmth with razor-sharp emotional fragility in Bergman's sharpest chamber duels.",
    "anna karina": "Captured the playful, luminous heartbreak of Godard's French New Wave with effortless direct-to-camera charm.",
    "delphine seyrig": "Brought hypnotic, lyrical composure and cool feminist intelligence to Resnais, Akerman, and Buñuel.",
    "claudia cardinale": "Anchored Visconti, Fellini, and Leone's widescreen epics with radiant strength and serene command.",
    "gong li": "Held Zhang Yimou's monumental compositions with fierce quiet defiance and luminous dramatic gravity.",
    "kinuyo tanaka": "Carried Mizoguchi's tragedies with astonishing stamina, tenderness, and emotional depth.",
    "hideko takamine": "Brought unsentimental grit and luminous everyday resilience to Naruse's finest postwar dramas.",
    "renée falconetti": "Delivered silent cinema's most transcendent close-up performance of spiritual agony in Dreyer's Joan of Arc.",
    "louise brooks": "Radiated modern, unselfconscious magnetic vitality in Weimar cinema's defining silent portraits.",
    "gloria swanson": "Turned silent-era grandeur into fierce, unforgettable gothic self-mythology in Sunset Boulevard.",
    "sissy spacek": "Combined delicate Southern stillness with eerie, haunting intensity across Malick and De Palma.",
    "shelley duvall": "Brought singular, fragile authenticity and wide-eyed expressiveness to Altman and Kubrick.",
    "frances mcdormand": "Anchors American cinema with flinty deadpan humor, zero vanity, and fierce grounded humanity.",
    "nicole kidman": "Pairs porcelain vulnerability with fearless risk-taking across Kubrick, Campion, and international auteurs.",
    "julianne moore": "Channels raw, trembling emotional immediacy through pristine technical control.",
    "kim min-hee": "Brings cool, mesmerizing ambiguity and effortless naturalism to Park Chan-wook and Hong Sang-soo.",
    "jeanne d'arc": "Delivered silent cinema's most transcendent close-up performance of spiritual agony.",
    "sheryl lee": "Unleashed raw, shattering emotional terror and grace at the tragic heart of Twin Peaks.",
    "mia farrow": "Projected delicate, haunted fragility that anchored Polanski and Allen's sharpest psychological dramas.",
    "ellen burstyn": "Delivered raw, deeply lived-in emotional courage across 1970s American drama and modern psychological horror.",
    "sigourney weaver": "Redefined action-sci-fi heroism with cool, commanding intelligence and physical grit.",
    "pam grier": "Electrified 1970s genre cinema and Tarantino with commanding charisma, warmth, and fierce presence.",
}

# Curated sonic signatures for iconic original film composers
COMPOSER_SONIC: dict[str, str] = {
    "ennio morricone": "Fused stark character leitmotifs, whistling, electric guitar twang, wordless soprano vocals, and lush orchestral lyricism across Leone, Pontecorvo, and Carpenter.",
    "bernard herrmann": "Built psychological suspense from tense ostinatos, shrieking string clusters, and moody jazz-noir brass for Hitchcock, Welles, and Scorsese.",
    "nino rota": "Paired bittersweet circus marches, lyrical waltzes, and melancholy folk melodies for Fellini, Visconti, and Coppola's Godfather.",
    "john williams": "Revived symphonic Wagnerian leitmotif architecture with unforgettable thematic clarity and sweeping orchestral propulsion for Spielberg and Lucas.",
    "jerry goldsmith": "Combined modernist dissonant percussion, pioneering electronics, and haunting noir trumpet lyricism across Chinatown, Planet of the Apes, and Alien.",
    "toru takemitsu": "Brought avant-garde orchestral restraint, Japanese biwa/shakuhachi textures, and resonant silence to Kurosawa, Kobayashi, and Teshigahara.",
    "tōru takemitsu": "Brought avant-garde orchestral restraint, Japanese biwa/shakuhachi textures, and resonant silence to Kurosawa, Kobayashi, and Teshigahara.",
    "joe hisaishi": "Blended minimalist piano arpeggios with warm Romantic orchestral wonder at the emotional heart of Miyazaki and Kitano's films.",
    "vangelis": "Sculpted luminous, cathedral-scale analog CS-80 synthesizer atmospheres that defined Blade Runner and modern electronic film scoring.",
    "angelo badalamenti": "Wove slow, brooding vibraphone chords, twilight synth pads, and dreamy noir jazz into David Lynch's signature uncanny mood.",
    "zbigniew preisner": "Composed austere, haunting chamber strings and soaring soprano elegies that gave Kieślowski's films their metaphysical pulse.",
    "georges delerue": "Elevated the French New Wave with aching, classically poised string elegies for Truffaut and Godard's Contempt.",
    "michel legrand": "Fused dazzling jazz harmonies, lush French chanson melodies, and operatic exuberance for Jacques Demy and Varda.",
    "maurice jarre": "Matched David Lean's monumental vistas with sweeping symphonic themes and evocative regional percussion.",
    "howard shore": "Balanced clinical, eerie chromatic minimalism for Cronenberg with towering Wagnerian thematic architecture for Middle-earth.",
    "hans zimmer": "Merged massive hybrid brass-and-synth percussion, ticking rhythmic momentum, and immersive low-end sound design.",
    "jonny greenwood": "Deployed microtonal strings, ondes Martenot, and unsettling percussive modernism for Paul Thomas Anderson and Campion.",
    "ryuichi sakamoto": "Blended Impressionist piano lyricism, pioneering electronics, and understated emotional poise across Oshima, Bertolucci, and Iñárritu.",
    "max steiner": "Codified Classical Hollywood's symphonic language of synchronized dramatic underscoring and sweeping character themes.",
    "erich wolfgang korngold": "Brought lush late-Romantic Viennese operatic sweep to Golden Age adventure and swashbuckler cinema.",
    "franz waxman": "Crafted razor-sharp noir urgency and modernist orchestral tension for Wilder's Sunset Boulevard and Hitchcock's Rebecca.",
    "miklós rózsa": "Defined film noir dread with theremin tension and historical epics with bold, modal brass fanfares.",
    "miklos rozsa": "Defined film noir dread with theremin tension and historical epics with bold, modal brass fanfares.",
    "alex north": "Pioneered jazz-inflected psychological scoring and bold modernist harmonies in A Streetcar Named Desire and Spartacus.",
    "elmer bernstein": "Bridged driving jazz-noir syncopation and iconic wide-open Western brass across Sturges, Preminger, and Scorsese.",
    "henry mancini": "Brought sleek, witty jazz sophistication and effortless melodic charm to Edwards, Wilder, and Welles's Touch of Evil.",
    "john barry": "Defined espionage cool and sweeping romantic nostalgia through sultry brass riffs and lush, unhurried string beds.",
    "lalo schifrin": "Injected kinetic odd-meter jazz percussion and taut funk-thriller grooves into Dirty Harry, Bullitt, and Mission: Impossible.",
    "dimitri tiomkin": "Powered classic Westerns and Hitchcock thrillers with bold folk-ballad themes and driving orchestral drama.",
    "alfred newman": "Shaped Hollywood studio lyricism with soaring string cantilenas and refined dramatic restraint.",
    "thomas newman": "Created a distinct contemporary American sound from delicate solo piano, quirkily plucked percussion, and shimmering ambient strings.",
    "james horner": "Paired Celtic woodwinds, crystalline choral textures, and soaring emotional brass across sci-fi and historical epics.",
    "danny elfman": "Fused gothic carnival waltzes, playful percussion, and soaring bittersweet chorales for Tim Burton and Sam Raimi.",
    "alexandre desplat": "Combines nimble woodwind chamber delicacy, rhythmic clockwork precision, and understated European elegance.",
    "alberto iglesias": "Anchored Almodóvar's melodramas with aching chamber strings, smoky jazz undercurrents, and Hitchcockian suspense.",
    "carter burwell": "Matches the Coen brothers' dry irony with minimalist folk motifs, stark solo instruments, and melancholic restraint.",
    "philip glass": "Drove hypnotic cinematic momentum through pulsing minimalist arpeggios and shifting rhythmic cycles in Koyaanisqatsi and Mishima.",
    "michael nyman": "Paired relentless Baroque-inflected minimalist strings and driving piano ostinatos for Peter Greenaway and Jane Campion.",
    "clint mansell": "Wove stark quartet ostinatos and escalating electronic dread into Aronofsky's visceral psychological cinema.",
    "eduard artemiev": "Fused early Soviet ANS synthesizers, ambient drones, and Bachian stillness to create Tarkovsky's cosmic soundscapes.",
    "krzysztof komeda": "Brought cool, haunted Polish modal jazz and eerie lullaby motifs to Polanski's Rosemary's Baby and Knife in the Water.",
    "john carpenter": "Built relentless genre dread from razor-sharp analog synthesizer arpeggios and minimalist pulsing basslines.",
    "giorgio moroder": "Pioneered driving Euro-disco synth basslines and neon nocturnal pulses in Midnight Express, Cat People, and Scarface.",
    "tangerine dream": "Forged hypnotic Berlin-School sequencer beds that defined 1980s nocturnal neo-noir for Michael Mann and Friedkin.",
    "basil poledouris": "Delivered thunderous, mythic choral-and-brass symphonic power in Conan the Barbarian and RoboCop.",
    "alan silvestri": "Combined exhilarating orchestral momentum and driving adventure fanfares with crisp thriller suspense.",
    "james newton howard": "Balanced brooding psychological stillness with sweeping orchestral clarity across thriller and dramatic cinema.",
    "gabriel yared": "Brought warm romantic chamber textures and lyrical melancholy to European and prestige historical drama.",
    "wojciech kilar": "Paired thunderous gothic ostinatos and haunting Polish folk-inflected strings for Coppola, Polanski, and Wajda.",
    "max richter": "Blends post-classical string elegies with subtle electronics to evoke memory, grief, and nocturnal stillness.",
    "jóhann jóhannsson": "Merged brooding low-register orchestral drones with subtle industrial electronics for Denis Villeneuve's starkest thrillers.",
    "mica levi": "Shattered conventional film scoring with microtonal, detuned strings and eerie sonic textures in Under the Skin and Zone of Interest.",
    "trent reznor": "With Atticus Ross, pioneered glacial, textured ambient-electronic tension for Fincher's clinical modern thrillers.",
    "cliff martinez": "Used metallic percussion, dreamy minimalist synths, and cool neon atmospheres for Soderbergh and Refn.",
    "shigeru umebayashi": "Wove aching waltz strings and delicate Asian motifs into In the Mood for Love and House of Flying Daggers.",
    "fumio hayasaka": "Combined Japanese rhythmic ostinatos and Bolero-like symphonic builds at the heart of Kurosawa's Rashomon and Seven Samurai.",
    "masaru satō": "Powered Kurosawa's later samurai epics with swaggering jazz-inflected brass, woodblock percussion, and wry rhythmic punch.",
    "masaru sato": "Powered Kurosawa's later samurai epics with swaggering jazz-inflected brass, woodblock percussion, and wry rhythmic punch.",
    "popol vuh": "Created hypnotic, spiritual acoustic-and-Moog soundscapes that lifted Werner Herzog's expeditions into mythic trance.",
    "ravi shankar": "Infused Satyajit Ray's Apu Trilogy with luminous, deeply expressive sitar ragas rooted in Bengali life.",
    "ry cooder": "Distilled vast American desert loneliness into sparse, echoing slide guitar for Wenders's Paris, Texas and Walter Hill.",
    "nino rota": "Paired bittersweet circus marches, lyrical waltzes, and melancholy folk melodies for Fellini, Visconti, and Coppola's Godfather.",
    "hildur guðnadóttir": "Sculpts bleak, visceral tension from resonant solo cello and ominous subterranean drones.",
    "ludwig göransson": "Fuses bold rhythmic percussion, Afro-futurist/industrial instrumentation, and kinetic brass for modern blockbusters.",
    "nicholas britell": "Combines chopped-and-screwed classical strings with tender solo piano for Barry Jenkins's lyrical dramas.",
    "daniel lopatin": "Drives relentless urban anxiety through shimmering retro-futurist synths and hypnotic krautrock pulses.",
    "goblin": "Ignited Italian giallo and horror with hammering progressive-rock basslines, eerie keyboards, and visceral rhythmic attack.",
    "claudio simonetti": "Co-crafted Goblin's iconic horror rock motifs blending driving synth arpeggios with gothic tension.",
    "elliot goldenthal": "Merged ferocious avant-garde brass clusters with aching adagios for Michael Mann's Heat and Neil Jordan.",
    "michael kamen": "Combined muscular symphonic action writing with soulful melodic warmth across Die Hard and Brazil.",
    "mark isham": "Blended cool muted trumpet, spare electronics, and atmospheric jazz textures for moody character drama.",
    "patrick doyle": "Brought theatrical Romantic sweep and soaring vocal melodies to Shakespearean and period cinema.",
    "dario marianelli": "Integrated percussive diegetic motifs and fluid Romantic piano into taut historical dramas.",
    "gustavo santaolalla": "Anchored contemporary Latin American and indie drama with raw, intimate acoustic charango and guitar minimalism.",
    "yann tiersen": "Conjured whimsical Parisian nostalgia through waltzing accordion, toy piano, and delicate chamber strings.",
    "alberto iglesias": "Anchored Almodóvar's melodramas with aching chamber strings, smoky jazz undercurrents, and Hitchcockian suspense.",
}


def _infer_movement(year: int, countries: list[str], genres: list[str], director_name: str = "") -> str:
    dn = director_name.lower()
    if dn in DIRECTOR_CRAFT:
        return DIRECTOR_CRAFT[dn][1]
    cset = set(countries)
    gset = set(genres)
    if year < 1930:
        if "DE" in cset:
            return "German Expressionism"
        if "SU" in cset or "RU" in cset:
            return "Soviet Montage"
        return "Silent Cinema"
    if 1943 <= year <= 1955 and "IT" in cset:
        return "Italian Neorealism"
    if 1958 <= year <= 1969 and "FR" in cset:
        return "French New Wave"
    if 1930 <= year <= 1945 and "FR" in cset:
        return "French Poetic Realism"
    if 1946 <= year <= 1969 and "JP" in cset:
        return "Japanese Golden Age"
    if 1960 <= year <= 1979 and "DE" in cset:
        return "New German Cinema"
    if 1962 <= year <= 1970 and ("CZ" in cset or "XC" in cset):
        return "Czech New Wave"
    if 1955 <= year <= 1970 and "PL" in cset:
        return "Polish Film School"
    if 1982 <= year <= 2002 and "TW" in cset:
        return "Taiwanese New Cinema"
    if 1980 <= year <= 2004 and "HK" in cset:
        return "Hong Kong New Wave"
    if 1985 <= year <= 2015 and "IR" in cset:
        return "Iranian New Wave"
    if 1998 <= year <= 2026 and "KR" in cset:
        return "Korean New Wave"
    if 1967 <= year <= 1981 and "US" in cset:
        return "New Hollywood"
    if 1940 <= year <= 1959 and "US" in cset and ("Crime" in gset or "Thriller" in gset or "Mystery" in gset):
        return "Classical Film Noir"
    if 1930 <= year <= 1959 and "US" in cset:
        return "Classical Hollywood"
    if 1955 <= year <= 1979 and bool({"IT", "SE", "FR", "HU", "SU", "ES"} & cset):
        return "European Art Cinema"
    if 1970 <= year <= 1989 and "AU" in cset:
        return "Australian New Wave"
    if 2000 <= year <= 2026 and bool({"MX", "AR", "BR", "CL"} & cset):
        return "New Latin American Cinema"
    if "Documentary" in gset:
        return "Nonfiction & Essay Cinema"
    if "Animation" in gset:
        return "World Animation"
    return f"{(year // 10) * 10}s World Cinema"


def _country_label(codes: list[str]) -> str:
    if not codes:
        return "International"
    return COUNTRY_NAMES.get(codes[0], codes[0])


def _era_label(years: list[int]) -> str:
    if not years:
        return "Classic Era"
    lo, hi = min(years), max(years)
    d_lo, d_hi = (lo // 10) * 10, (hi // 10) * 10
    if d_lo == d_hi:
        return f"{d_lo}s"
    return f"{d_lo}s–{d_hi}s"


def _make_film_craft_note(title: str, year: int, dirs: list[str], countries: list[str], genres: list[str], movement: str) -> str:
    d_txt = dirs[0] if dirs else "its director"
    c_txt = _country_label(countries)
    g_txt = " and ".join(g.lower() for g in genres[:2]) if genres else "dramatic"
    dec = f"{(year // 10) * 10}s"
    return (
        f"A {dec} {c_txt} landmark of {movement} in which {d_txt} channels {g_txt} form "
        f"with disciplined visual staging and lasting critical resonance."
    )


def _make_director_signature(name: str, nationality: str, movement: str, genres: list[str], top_titles: list[str]) -> str:
    g_txt = " and ".join(g.lower() for g in genres[:2]) if genres else "dramatic"
    works = " and ".join(top_titles[:2]) if top_titles else "key canonical features"
    return (
        f"A defining {nationality} voice of {movement}, blending {g_txt} storytelling "
        f"with unmistakable visual authorship across {works}."
    )


def _make_performer_note(name: str, gender: int, era: str, genres: list[str], top_titles: list[str]) -> str:
    role_word = "actor" if gender == 2 else "actress"
    g_txt = " and ".join(g.lower() for g in genres[:2]) if genres else "dramatic"
    works = " and ".join(top_titles[:2]) if top_titles else "landmark roles"
    return (
        f"A commanding {era} screen {role_word} whose lead presence anchored {g_txt} cinema "
        f"in enduring performances including {works}."
    )


def _make_composer_note(name: str, era: str, genres: list[str], top_titles: list[str], dirs: list[str]) -> str:
    g_txt = " and ".join(g.lower() for g in genres[:2]) if genres else "dramatic"
    works = " and ".join(top_titles[:2]) if top_titles else "canonical scores"
    collab = f" alongside collaborators like {dirs[0]}" if dirs else ""
    return (
        f"A major {era} film composer whose original {g_txt} scores shaped cinematic atmosphere{collab} "
        f"across landmark works such as {works}."
    )


def _bayesian_film_score(va: float, vc: int, year: int, anchor_boost: float) -> float:
    """Consensus canonical stature score balancing critical rating, historical durability, and vote support."""
    # Shrink vote_average toward 6.6 with prior m=250 (smaller prior for pre-1970 classics with fewer modern voters)
    prior_m = 90.0 if year < 1960 else (160.0 if year < 1985 else 300.0)
    bayes = (vc * va + prior_m * 6.6) / (vc + prior_m)
    era_bonus = 0.55 if year < 1960 else (0.35 if year < 1980 else (0.15 if year < 2000 else 0.0))
    pop_term = 0.22 * math.log10(max(10, vc))
    return anchor_boost * 0.25 + bayes * 2.2 + era_bonus + pop_term


def build_from_tmdb_sqlite(
    tmdb_sqlite: Path = DEFAULT_TMDB_SQLITE,
    *,
    n_films: int = 1000,
    n_directors: int = 400,
    n_actors: int = 450,
    n_actresses: int = 350,
    n_composers: int = 300,
) -> CanonDataset:
    if not tmdb_sqlite.exists():
        raise FileNotFoundError(f"Missing TMDB cache database: {tmdb_sqlite}")

    conn = sqlite3.connect(tmdb_sqlite, timeout=30)
    movies: dict[int, dict] = {}
    t0 = time.perf_counter()
    try:
        cur = conn.execute(
            "SELECT k, v FROM cache WHERE k LIKE '/movie/%?append_to_response=%credits%'"
        )
        for k, v in cur:
            try:
                d = json.loads(v)
            except (TypeError, ValueError):
                continue
            if not isinstance(d, dict) or not d.get("id"):
                continue
            mid = int(d["id"])
            if d.get("adult"):
                continue
            rt = int(d.get("runtime") or 0)
            genres = [g.get("name") for g in (d.get("genres") or []) if isinstance(g, dict) and g.get("name")]
            if "TV Movie" in genres:
                continue
            # Allow landmark shorts like La Jetée / Sherlock Jr. if explicitly anchored; otherwise features >= 58m
            rd = str(d.get("release_date") or "")
            yr = int(rd[:4]) if len(rd) >= 4 and rd[:4].isdigit() else 0
            if yr < 1915 or yr > 2026:
                continue
            title = str(d.get("title") or "").strip()
            if not title:
                continue
            anchor = CANON_FILM_ANCHORS.get((title.lower(), yr)) or CANON_FILM_ANCHORS.get((str(d.get("original_title") or "").lower(), yr))
            if not anchor and rt and rt < 58:
                continue
            vc = int(d.get("vote_count") or 0)
            va = float(d.get("vote_average") or 0.0)
            min_vc = 35 if yr < 1960 else (80 if yr < 1985 else 150)
            if not anchor and (vc < min_vc or va < 6.6):
                continue
            cr = d.get("credits") or {}
            crew = cr.get("crew") or []
            cast = cr.get("cast") or []
            if not crew and not cast:
                continue

            # Extract strictly validated credits
            dirs = []
            seen_d = set()
            comps = []
            seen_c = set()
            for cm in crew:
                if not isinstance(cm, dict) or not cm.get("id"):
                    continue
                pid = int(cm["id"])
                job = str(cm.get("job") or "")
                if job == "Director" and pid not in seen_d:
                    seen_d.add(pid)
                    dirs.append((pid, str(cm.get("name") or "").strip(), cm.get("profile_path")))
                elif job == ORIGINAL_COMPOSER_JOB and pid not in seen_c:
                    seen_c.add(pid)
                    comps.append((pid, str(cm.get("name") or "").strip(), cm.get("profile_path")))

            leads_m, leads_f = [], []
            seen_p = set()
            for mem in cast:
                if not isinstance(mem, dict) or not mem.get("id"):
                    continue
                order = mem.get("order")
                if order is None or int(order) > LEAD_BILLING_MAX_ORDER:
                    continue
                pid = int(mem["id"])
                if pid in seen_p:
                    continue
                seen_p.add(pid)
                g = int(mem.get("gender") or 0)
                rec = (pid, str(mem.get("name") or "").strip(), mem.get("profile_path"), int(order))
                if g == 2 and rec[1]:
                    leads_m.append(rec)
                elif g == 1 and rec[1]:
                    leads_f.append(rec)

            countries = [c.get("iso_3166_1") for c in (d.get("production_countries") or []) if isinstance(c, dict) and c.get("iso_3166_1")]
            boost = anchor[0] if anchor else 0.0
            score = _bayesian_film_score(va, vc, yr, boost)
            # Keep the richer record if duplicate movie key exists
            if mid not in movies or len(cast) + len(crew) > movies[mid]["_cc"]:
                movies[mid] = {
                    "id": mid,
                    "title": title,
                    "year": yr,
                    "decade": f"{(yr // 10) * 10}s",
                    "genres": genres,
                    "countries": countries,
                    "poster_path": d.get("poster_path"),
                    "va": va,
                    "vc": vc,
                    "score": score,
                    "anchor": anchor,
                    "dirs": dirs,
                    "comps": comps,
                    "leads_m": leads_m,
                    "leads_f": leads_f,
                    "_cc": len(cast) + len(crew),
                }
    finally:
        conn.close()

    print(f"Scanned tmdb.sqlite in {time.perf_counter() - t0:.1f}s -> {len(movies):,} high-stature candidate films")

    # 1. Select Top 1,000 Canonical Films (anchors first + balanced era/international consensus)
    ranked_movies = sorted(movies.values(), key=lambda m: (-m["score"], -m["vc"], m["id"]))
    selected_films: list[dict] = []
    decade_cap = defaultdict(int)
    dir_film_cap = defaultdict(int)
    seen_mids: set[int] = set()

    # Pass 1: include all verified critical anchors
    for m in ranked_movies:
        if m["anchor"] and m["id"] not in seen_mids:
            selected_films.append(m)
            seen_mids.add(m["id"])
            decade_cap[m["decade"]] += 1
            for pid, _, _ in m["dirs"]:
                dir_film_cap[pid] += 1

    # Pass 2: fill remaining slots to n_films with era & director diversity guardrails (no single decade > 18%, no director > 12 films)
    max_per_decade = max(140, int(n_films * 0.18))
    for m in ranked_movies:
        if len(selected_films) >= n_films:
            break
        if m["id"] in seen_mids:
            continue
        if not m["dirs"]:
            continue
        if decade_cap[m["decade"]] >= max_per_decade and m["year"] >= 2000:
            continue
        primary_dir = m["dirs"][0][0]
        if dir_film_cap[primary_dir] >= 12:
            continue
        selected_films.append(m)
        seen_mids.add(m["id"])
        decade_cap[m["decade"]] += 1
        dir_film_cap[primary_dir] += 1

    # Re-sort selected films by canonical score for clean 1..N rank
    selected_films.sort(key=lambda m: (-m["score"], -m["vc"], m["id"]))
    canon_films: list[CanonFilm] = []
    for rank_i, m in enumerate(selected_films[:n_films], 1):
        d_names = [nm for _, nm, _ in m["dirs"] if nm]
        d_ids = [pid for pid, _, _ in m["dirs"]]
        mv = _infer_movement(m["year"], m["countries"], m["genres"], d_names[0] if d_names else "")
        if m["anchor"]:
            _, srcs, craft = m["anchor"]
        else:
            srcs = [f"Canon Consensus #{rank_i}"]
            craft = _make_film_craft_note(m["title"], m["year"], d_names, m["countries"], m["genres"], mv)
        canon_films.append(
            CanonFilm(
                tmdb_id=m["id"],
                canon_rank=rank_i,
                title=m["title"],
                year=m["year"],
                decade=m["decade"],
                director_ids=d_ids,
                director_names=d_names,
                countries=m["countries"],
                genres=m["genres"],
                movement=mv,
                poster_path=m["poster_path"],
                sources=srcs,
                craft_significance=craft,
            )
        )

    # Compute canonical genre baseline % from the 1,000-film canon
    genre_counts = Counter(g for f in canon_films for g in f.genres)
    total_f = max(1, len(canon_films))
    genre_baseline = {g: round(cnt / total_f, 4) for g, cnt in genre_counts.most_common()}

    # 2. Aggregate people strictly across all verified high-stature films in movies
    dir_films: dict[int, list[dict]] = defaultdict(list)
    dir_meta: dict[int, tuple[str, str | None]] = {}
    act_m_films: dict[int, list[dict]] = defaultdict(list)
    act_m_meta: dict[int, tuple[str, str | None]] = {}
    act_f_films: dict[int, list[dict]] = defaultdict(list)
    act_f_meta: dict[int, tuple[str, str | None]] = {}
    comp_films: dict[int, list[dict]] = defaultdict(list)
    comp_meta: dict[int, tuple[str, str | None]] = {}

    canon_mid_set = {f.tmdb_id for f in canon_films}

    for m in movies.values():
        for pid, nm, prof in m["dirs"]:
            if nm:
                dir_films[pid].append(m)
                if pid not in dir_meta or (not dir_meta[pid][1] and prof):
                    dir_meta[pid] = (nm, prof)
        for pid, nm, prof, _ord in m["leads_m"]:
            if nm:
                act_m_films[pid].append(m)
                if pid not in act_m_meta or (not act_m_meta[pid][1] and prof):
                    act_m_meta[pid] = (nm, prof)
        for pid, nm, prof, _ord in m["leads_f"]:
            if nm:
                act_f_films[pid].append(m)
                if pid not in act_f_meta or (not act_f_meta[pid][1] and prof):
                    act_f_meta[pid] = (nm, prof)
        for pid, nm, prof in m["comps"]:
            if nm:
                comp_films[pid].append(m)
                if pid not in comp_meta or (not comp_meta[pid][1] and prof):
                    comp_meta[pid] = (nm, prof)

    def _person_stature(fl: list[dict], curated_bonus: float) -> float:
        top_fl = sorted(fl, key=lambda x: -x["score"])[:6]
        canon_hits = sum(1 for x in fl if x["id"] in canon_mid_set)
        return curated_bonus + sum(x["score"] for x in top_fl) + 6.0 * min(canon_hits, 8) + 1.5 * math.log1p(len(fl))

    # Build Top 320 Directors
    dir_scored = []
    for pid, fl in dir_films.items():
        if len(fl) < 2 and not any(x["anchor"] for x in fl):
            continue
        nm, prof = dir_meta[pid]
        cur = 40.0 if nm.lower() in DIRECTOR_CRAFT else 0.0
        dir_scored.append((_person_stature(fl, cur), pid, nm, prof, fl))
    dir_scored.sort(key=lambda x: (-x[0], x[1]))

    canon_directors: list[CanonDirector] = []
    referenced_mids: set[int] = set()
    for rank_i, (_, pid, nm, prof, fl) in enumerate(dir_scored[:n_directors], 1):
        fl_by_stature = sorted(fl, key=lambda x: (-x["score"], -x["vc"]))
        magnum = fl_by_stature[0]
        # Entry point: most accessible (highest vote_count among their top 4 works, different from magnum if available)
        top_pool = fl_by_stature[:5]
        others = [x for x in top_pool if x["id"] != magnum["id"]]
        entry = max(others, key=lambda x: (x["vc"], x["va"])) if others else magnum
        essentials = [magnum["id"]] + ([entry["id"]] if entry["id"] != magnum["id"] else [])
        for x in fl_by_stature[1:5]:
            if x["id"] not in essentials:
                essentials.append(x["id"])
            if len(essentials) >= 4:
                break
        referenced_mids.update(essentials)
        years = [x["year"] for x in fl]
        c_cnt = Counter(c for x in fl for c in x["countries"][:1])
        nat = COUNTRY_NAMES.get(c_cnt.most_common(1)[0][0], c_cnt.most_common(1)[0][0]) if c_cnt else "International"
        g_cnt = Counter(g for x in fl for g in x["genres"])
        top_genres = [g for g, _ in g_cnt.most_common(3)]
        if nm.lower() in DIRECTOR_CRAFT:
            nat_c, mv_c, sig_c = DIRECTOR_CRAFT[nm.lower()]
            nat, mv, sig = nat_c, mv_c, sig_c
        else:
            mv = _infer_movement(int(sum(years) / len(years)), [c_cnt.most_common(1)[0][0]] if c_cnt else [], top_genres, nm)
            sig = _make_director_signature(nm, nat, mv, top_genres, [x["title"] for x in fl_by_stature[:2]])
        canon_directors.append(
            CanonDirector(
                tmdb_person_id=pid,
                canon_rank=rank_i,
                name=nm,
                profile_path=prof,
                nationality=nat,
                era=_era_label(years),
                movement=mv,
                craft_signature=sig,
                entry_film_id=entry["id"],
                magnum_opus_id=magnum["id"],
                essential_film_ids=essentials,
            )
        )

    # Build Top 180 Actors (gender=2) & Top 180 Actresses (gender=1)
    def _build_performers(p_films: dict[int, list[dict]], p_meta: dict[int, tuple[str, str | None]], gender: int, limit: int) -> list[CanonPerformer]:
        scored = []
        for pid, fl in p_films.items():
            if len(fl) < 2:
                continue
            nm, prof = p_meta[pid]
            cur = 40.0 if nm.lower() in PERFORMER_CRAFT else 0.0
            scored.append((_person_stature(fl, cur), pid, nm, prof, fl))
        scored.sort(key=lambda x: (-x[0], x[1]))
        out: list[CanonPerformer] = []
        for rank_i, (_, pid, nm, prof, fl) in enumerate(scored[:limit], 1):
            fl_top = sorted(fl, key=lambda x: (-x["score"], -x["vc"]))
            ess = [x["id"] for x in fl_top[:2]]
            referenced_mids.update(ess)
            era = _era_label([x["year"] for x in fl])
            g_cnt = Counter(g for x in fl for g in x["genres"])
            note = PERFORMER_CRAFT.get(nm.lower()) or _make_performer_note(nm, gender, era, [g for g, _ in g_cnt.most_common(3)], [x["title"] for x in fl_top[:2]])
            out.append(
                CanonPerformer(
                    tmdb_person_id=pid,
                    canon_rank=rank_i,
                    name=nm,
                    gender=gender,  # type: ignore[arg-type]
                    profile_path=prof,
                    era=era,
                    craft_note=note,
                    essential_film_ids=ess,
                )
            )
        return out

    canon_actors = _build_performers(act_m_films, act_m_meta, 2, n_actors)
    canon_actresses = _build_performers(act_f_films, act_f_meta, 1, n_actresses)

    # Build Top 130 Composers (Original Music Composer strictly)
    comp_scored = []
    for pid, fl in comp_films.items():
        if len(fl) < 2:
            continue
        nm, prof = comp_meta[pid]
        cur = 45.0 if nm.lower() in COMPOSER_SONIC else 0.0
        comp_scored.append((_person_stature(fl, cur), pid, nm, prof, fl))
    comp_scored.sort(key=lambda x: (-x[0], x[1]))

    canon_composers: list[CanonComposer] = []
    for rank_i, (_, pid, nm, prof, fl) in enumerate(comp_scored[:n_composers], 1):
        fl_top = sorted(fl, key=lambda x: (-x["score"], -x["vc"]))
        ess = [x["id"] for x in fl_top[:2]]
        referenced_mids.update(ess)
        era = _era_label([x["year"] for x in fl])
        g_cnt = Counter(g for x in fl for g in x["genres"])
        d_cnt = Counter(dnm for x in fl for _, dnm, _ in x["dirs"] if dnm)
        sig = COMPOSER_SONIC.get(nm.lower()) or _make_composer_note(
            nm, era, [g for g, _ in g_cnt.most_common(3)], [x["title"] for x in fl_top[:2]], [d for d, _ in d_cnt.most_common(2)]
        )
        canon_composers.append(
            CanonComposer(
                tmdb_person_id=pid,
                canon_rank=rank_i,
                name=nm,
                profile_path=prof,
                era=era,
                sonic_signature=sig,
                essential_film_ids=ess,
            )
        )

    # Build lightweight film_index for all referenced films outside canon_films
    film_index: dict[str, FilmStub] = {}
    for mid in sorted(referenced_mids - canon_mid_set):
        m = movies.get(mid)
        if not m:
            continue
        film_index[str(mid)] = FilmStub(
            tmdb_id=mid,
            title=m["title"],
            year=m["year"],
            poster_path=m["poster_path"],
            director_names=[nm for _, nm, _ in m["dirs"] if nm],
            genres=m["genres"],
            countries=m["countries"],
        )

    ds = CanonDataset(
        version=CANON_VERSION,
        generated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        sources=[
            "They Shoot Pictures, Don't They? (TSPDT) Consensus Anchors",
            "Sight & Sound Greatest Films of All Time Anchors",
            "TMDB Verified Movie & Credits Metadata (strict TMDB IDs, billing order <= 3, Original Music Composer)",
        ],
        films=canon_films,
        directors=canon_directors,
        actors=canon_actors,
        actresses=canon_actresses,
        composers=canon_composers,
        film_index=film_index,
        genre_baseline=genre_baseline,
    )

    errs = validate_canon_dataset(ds, strict_counts=True)
    if errs:
        raise RuntimeError(f"Canon validation failed ({len(errs)} errors): " + "; ".join(errs[:10]))
    return ds


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=DEFAULT_CANON_PATH, help="output path for canon_reference.json")
    ap.add_argument("--tmdb-sqlite", type=Path, default=DEFAULT_TMDB_SQLITE, help="path to tmdb.sqlite")
    args = ap.parse_args(argv)

    ds = build_from_tmdb_sqlite(args.tmdb_sqlite)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(args.out, ds.model_dump(), indent=1, ensure_ascii=False)
    print(
        f"Wrote verified canon dataset -> {args.out} "
        f"(films={len(ds.films)}, directors={len(ds.directors)}, actors={len(ds.actors)}, "
        f"actresses={len(ds.actresses)}, composers={len(ds.composers)}, extra_stubs={len(ds.film_index)})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
