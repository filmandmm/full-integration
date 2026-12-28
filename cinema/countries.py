"""ISO 3166 country codes used by TMDB -> readable names (common ones; unknown codes pass through)."""
NAMES = {"US": "United States", "GB": "United Kingdom", "FR": "France", "DE": "Germany", "IT": "Italy", "ES": "Spain",
         "JP": "Japan", "KR": "South Korea", "CN": "China", "HK": "Hong Kong", "TW": "Taiwan", "IN": "India",
         "CA": "Canada", "AU": "Australia", "NZ": "New Zealand", "IE": "Ireland", "DK": "Denmark", "SE": "Sweden",
         "NO": "Norway", "FI": "Finland", "IS": "Iceland", "NL": "Netherlands", "BE": "Belgium", "LU": "Luxembourg",
         "CH": "Switzerland", "AT": "Austria", "PL": "Poland", "CZ": "Czechia", "SK": "Slovakia", "HU": "Hungary",
         "RO": "Romania", "BG": "Bulgaria", "GR": "Greece", "TR": "Turkey", "RU": "Russia", "SU": "Soviet Union",
         "UA": "Ukraine", "GE": "Georgia", "IR": "Iran", "IL": "Israel", "PS": "Palestine", "LB": "Lebanon",
         "EG": "Egypt", "MA": "Morocco", "TN": "Tunisia", "DZ": "Algeria", "ZA": "South Africa", "NG": "Nigeria", "SN": "Senegal",
         "BR": "Brazil", "AR": "Argentina", "MX": "Mexico", "CL": "Chile", "CO": "Colombia", "PE": "Peru",
         "CU": "Cuba", "UY": "Uruguay", "TH": "Thailand", "PH": "Philippines", "ID": "Indonesia", "MY": "Malaysia",
         "SG": "Singapore", "VN": "Vietnam", "PT": "Portugal", "RS": "Serbia", "HR": "Croatia", "SI": "Slovenia",
         "BA": "Bosnia", "YU": "Yugoslavia", "XC": "Czechoslovakia", "CS": "Serbia and Montenegro", "DD": "East Germany",
         "EE": "Estonia", "LV": "Latvia", "LT": "Lithuania", "KZ": "Kazakhstan", "MN": "Mongolia", "BT": "Bhutan",
         "PK": "Pakistan", "BD": "Bangladesh", "LK": "Sri Lanka", "QA": "Qatar", "SA": "Saudi Arabia", "AE": "UAE"}
LANGS = {"en": "English", "fr": "French", "ja": "Japanese", "ko": "Korean", "es": "Spanish", "de": "German",
         "it": "Italian", "zh": "Chinese", "cn": "Cantonese", "pt": "Portuguese", "ru": "Russian", "sv": "Swedish",
         "da": "Danish", "no": "Norwegian", "fi": "Finnish", "pl": "Polish", "hu": "Hungarian", "fa": "Persian",
         "tr": "Turkish", "th": "Thai", "hi": "Hindi", "ar": "Arabic", "nl": "Dutch", "el": "Greek", "cs": "Czech",
         "ro": "Romanian", "he": "Hebrew", "is": "Icelandic", "tl": "Tagalog", "id": "Indonesian", "uk": "Ukrainian"}


def country(c: str) -> str:
    return NAMES.get(c, c)


def language(l_: str) -> str:
    return LANGS.get(l_, l_)
