"""Functions a dataset query may call (design §7.3), chosen from `duckdb_functions()` of the pinned DuckDB.

Left out on purpose: anything that reads session or environment state (`current_setting`, `getvariable`,
`version`, `current_*`), runs SQL or other functions by name (`query`, `json_deserialize_sql`,
`list_aggregate`, `aggregate`, `apply`), is not deterministic (`random`, `uuid`, `now`, `today`, `age` of one
argument), raises or sleeps on purpose (`error`, `assert_true`, `sleep_ms`, `pg_sleep`), writes logs
(`write_log`), or can allocate without bound from a small input (`repeat`, `range`, `generate_series`, `lpad`,
`rpad`, `format`, `printf`, `list_resize`, `array_resize`, `factorial`, `bar`; the query process's memory
watch still bounds whatever else can grow). Every name here must exist in the pinned version
(`tests/test_dataset_sql_check.py`).
"""

OPERATORS = frozenset({
    "+", "-", "*", "/", "//", "%", "**", "^", "@",
    "=", "!=", "<", "<=", ">", ">=", "<=>",
    "||", "^@", "~~", "!~~", "~~*", "!~~*", "~~~",
    "&", "|", "~", "<<", ">>", "xor",
    "@>", "<@", "&&",
    "add", "subtract", "multiply", "divide", "fdiv", "mod",
})

MATH = frozenset({
    "abs", "acos", "asin", "atan", "atan2", "cbrt", "ceil", "ceiling", "cos", "cot", "degrees", "even", "exp",
    "floor", "fmod", "gcd", "greatest", "greatest_common_divisor", "isfinite", "isinf", "isnan", "lcm",
    "least", "least_common_multiple", "ln", "log", "log10", "log2", "pi", "pow", "power", "radians", "round",
    "round_even", "roundbankers", "sign", "signbit", "sin", "sqrt", "tan", "trunc", "bit_count",
})

TEXT = frozenset({
    "ascii", "char_length", "character_length", "chr", "concat", "concat_ws", "contains", "ends_with",
    "starts_with", "prefix", "suffix", "instr", "strpos", "position", "left", "right", "length", "len",
    "strlen", "octet_length", "bit_length", "lower", "upper", "lcase", "ucase", "ltrim", "rtrim", "trim",
    "replace", "reverse", "split_part", "string_split", "str_split", "string_split_regex", "str_split_regex",
    "string_to_array", "regexp_extract", "regexp_extract_all", "regexp_full_match", "regexp_matches",
    "regexp_replace", "regexp_split_to_array", "regexp_escape", "substr", "substring", "strip_accents",
    "nfc_normalize", "translate", "like_escape", "ilike_escape", "not_like_escape",
    "not_ilike_escape", "levenshtein", "damerau_levenshtein", "editdist3", "hamming", "jaccard",
    "jaro_similarity", "jaro_winkler_similarity", "mismatches", "length_grapheme", "left_grapheme",
    "right_grapheme", "substring_grapheme", "unicode", "ord", "array_to_string",
})

TIME = frozenset({
    "century", "date_add", "date_diff", "datediff", "date_part", "datepart", "date_sub", "datesub",
    "date_trunc", "datetrunc", "day", "dayname", "dayofmonth", "dayofweek", "dayofyear", "days_in_month",
    "decade", "epoch", "epoch_ms", "hour", "isodow", "isoyear", "julian", "last_day", "make_date",
    "make_time", "make_timestamp", "microsecond", "millennium", "millisecond", "minute", "month", "monthname",
    "quarter", "second", "strftime", "strptime", "try_strptime", "time_bucket", "to_days", "to_hours",
    "to_minutes", "to_months", "to_seconds", "to_weeks", "to_years", "to_timestamp", "week", "weekday",
    "weekofyear", "year", "yearweek",
})

CONDITIONAL = frozenset({"if", "nullif", "typeof"})

LISTS = frozenset({
    "list_value", "unnest", "list_contains", "list_has", "array_contains", "array_has", "list_has_any",
    "list_has_all", "array_has_any", "array_has_all", "list_extract", "list_element", "array_extract",
    "list_slice", "array_slice", "array_length", "list_sort", "array_sort", "list_reverse_sort",
    "array_reverse_sort", "list_distinct", "array_distinct", "list_unique", "array_unique", "flatten",
    "list_concat", "list_cat", "array_concat", "array_cat", "list_transform", "array_transform", "list_filter",
    "array_filter", "list_position", "list_indexof", "array_position", "array_indexof", "list_sum", "list_avg",
    "list_min", "list_max", "list_count", "list_string_agg", "cardinality",
})

AGGREGATES = frozenset({
    "any_value", "approx_count_distinct", "approx_quantile", "arbitrary", "arg_max", "arg_min", "argmax",
    "argmin", "array_agg", "avg", "bit_and", "bit_or", "bit_xor", "bool_and", "bool_or", "corr", "count",
    "count_if", "countif", "count_star", "covar_pop", "covar_samp", "entropy", "first", "last", "fsum", "favg",
    "kurtosis", "kurtosis_pop", "list", "listagg", "string_agg", "group_concat", "mad", "max", "max_by",
    "mean", "median", "min", "min_by", "mode", "product", "quantile", "quantile_cont", "quantile_disc",
    "regr_avgx", "regr_avgy", "regr_count", "regr_intercept", "regr_r2", "regr_slope", "regr_sxx", "regr_sxy",
    "regr_syy", "sem", "skewness", "stddev", "stddev_pop", "stddev_samp", "sum", "sumkahan", "kahan_sum",
    "var_pop", "var_samp", "variance", "histogram", "geomean", "geometric_mean", "weighted_avg", "wavg",
})

WINDOWS = frozenset({
    "cume_dist", "dense_rank", "first_value", "lag", "last_value", "lead", "nth_value", "ntile",
    "percent_rank", "rank", "row_number",
})

SCALARS = OPERATORS | MATH | TEXT | TIME | CONDITIONAL | LISTS
ALLOWED_FUNCTIONS = SCALARS | AGGREGATES
ALLOWED_WINDOW_FUNCTIONS = WINDOWS | AGGREGATES
TABLE_FUNCTIONS = frozenset({"unnest"})
