"""Dev source_task_id spellings for the tau2 trajectory tasks.

Generated from the 20 trajectory files that carry meta.task_id, with the
slug rule in archipelago-to-harbor scripts/generate_tau2_bench_tasks.py
(slug_of): lowercase, non-alphanumerics to dashes, and a sha1 suffix once
the slug passes 96 characters. Each key joins meta.task_id and task_name
with a bar, the field map's task_id_from order. Shared by tau2-bench-v2
and tau3-bench.
"""

TAU_TASKS = {
    "0|airline": "airline-0",
    "0|retail": "retail-0",
    "100|retail": "retail-100",
    "101|retail": "retail-101",
    "102|retail": "retail-102",
    "103|retail": "retail-103",
    "104|retail": "retail-104",
    "105|retail": "retail-105",
    "106|retail": "retail-106",
    "107|retail": "retail-107",
    "108|retail": "retail-108",
    "109|retail": "retail-109",
    "10|airline": "airline-10",
    "10|retail": "retail-10",
    "110|retail": "retail-110",
    "111|retail": "retail-111",
    "112|retail": "retail-112",
    "113|retail": "retail-113",
    "11|airline": "airline-11",
    "11|retail": "retail-11",
    "12|airline": "airline-12",
    "12|retail": "retail-12",
    "13|airline": "airline-13",
    "13|retail": "retail-13",
    "14|airline": "airline-14",
    "14|retail": "retail-14",
    "15|airline": "airline-15",
    "15|retail": "retail-15",
    "16|airline": "airline-16",
    "16|retail": "retail-16",
    "17|airline": "airline-17",
    "17|retail": "retail-17",
    "18|airline": "airline-18",
    "18|retail": "retail-18",
    "19|airline": "airline-19",
    "19|retail": "retail-19",
    "1|airline": "airline-1",
    "1|retail": "retail-1",
    "20|airline": "airline-20",
    "20|retail": "retail-20",
    "21|airline": "airline-21",
    "21|retail": "retail-21",
    "22|airline": "airline-22",
    "22|retail": "retail-22",
    "23|airline": "airline-23",
    "23|retail": "retail-23",
    "24|airline": "airline-24",
    "24|retail": "retail-24",
    "25|airline": "airline-25",
    "25|retail": "retail-25",
    "26|airline": "airline-26",
    "26|retail": "retail-26",
    "27|airline": "airline-27",
    "27|retail": "retail-27",
    "28|airline": "airline-28",
    "28|retail": "retail-28",
    "29|airline": "airline-29",
    "29|retail": "retail-29",
    "2|airline": "airline-2",
    "2|retail": "retail-2",
    "30|airline": "airline-30",
    "30|retail": "retail-30",
    "31|airline": "airline-31",
    "31|retail": "retail-31",
    "32|airline": "airline-32",
    "32|retail": "retail-32",
    "33|airline": "airline-33",
    "33|retail": "retail-33",
    "34|airline": "airline-34",
    "34|retail": "retail-34",
    "35|airline": "airline-35",
    "35|retail": "retail-35",
    "36|airline": "airline-36",
    "36|retail": "retail-36",
    "37|airline": "airline-37",
    "37|retail": "retail-37",
    "38|airline": "airline-38",
    "38|retail": "retail-38",
    "39|airline": "airline-39",
    "39|retail": "retail-39",
    "3|airline": "airline-3",
    "3|retail": "retail-3",
    "40|airline": "airline-40",
    "40|retail": "retail-40",
    "41|airline": "airline-41",
    "41|retail": "retail-41",
    "42|airline": "airline-42",
    "42|retail": "retail-42",
    "43|airline": "airline-43",
    "43|retail": "retail-43",
    "44|airline": "airline-44",
    "44|retail": "retail-44",
    "45|airline": "airline-45",
    "45|retail": "retail-45",
    "46|airline": "airline-46",
    "46|retail": "retail-46",
    "47|airline": "airline-47",
    "47|retail": "retail-47",
    "48|airline": "airline-48",
    "48|retail": "retail-48",
    "49|airline": "airline-49",
    "49|retail": "retail-49",
    "4|airline": "airline-4",
    "4|retail": "retail-4",
    "50|retail": "retail-50",
    "51|retail": "retail-51",
    "52|retail": "retail-52",
    "53|retail": "retail-53",
    "54|retail": "retail-54",
    "55|retail": "retail-55",
    "56|retail": "retail-56",
    "57|retail": "retail-57",
    "58|retail": "retail-58",
    "59|retail": "retail-59",
    "5|airline": "airline-5",
    "5|retail": "retail-5",
    "60|retail": "retail-60",
    "61|retail": "retail-61",
    "62|retail": "retail-62",
    "63|retail": "retail-63",
    "64|retail": "retail-64",
    "65|retail": "retail-65",
    "66|retail": "retail-66",
    "67|retail": "retail-67",
    "68|retail": "retail-68",
    "69|retail": "retail-69",
    "6|airline": "airline-6",
    "6|retail": "retail-6",
    "70|retail": "retail-70",
    "71|retail": "retail-71",
    "72|retail": "retail-72",
    "73|retail": "retail-73",
    "74|retail": "retail-74",
    "75|retail": "retail-75",
    "76|retail": "retail-76",
    "77|retail": "retail-77",
    "78|retail": "retail-78",
    "79|retail": "retail-79",
    "7|airline": "airline-7",
    "7|retail": "retail-7",
    "80|retail": "retail-80",
    "81|retail": "retail-81",
    "82|retail": "retail-82",
    "83|retail": "retail-83",
    "84|retail": "retail-84",
    "85|retail": "retail-85",
    "86|retail": "retail-86",
    "87|retail": "retail-87",
    "88|retail": "retail-88",
    "89|retail": "retail-89",
    "8|airline": "airline-8",
    "8|retail": "retail-8",
    "90|retail": "retail-90",
    "91|retail": "retail-91",
    "92|retail": "retail-92",
    "93|retail": "retail-93",
    "94|retail": "retail-94",
    "95|retail": "retail-95",
    "96|retail": "retail-96",
    "97|retail": "retail-97",
    "98|retail": "retail-98",
    "99|retail": "retail-99",
    "9|airline": "airline-9",
    "9|retail": "retail-9",
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|bad_wifi_calling|break_ap"
        "n_mms_setting|break_app_both_permissions|data_mode_off|data_usage_exceeded|u"
        "nseat_sim_card|user_abroad_roaming_disabled_off[PERSONA:Hard]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-calli"
        "ng-break-apn-m-2c9fa7a3"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|bad_wifi_calling|break_ap"
        "n_mms_setting|break_app_both_permissions|data_mode_off|data_usage_exceeded|u"
        "nseat_sim_card|user_abroad_roaming_disabled_on[PERSONA:Hard]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-calli"
        "ng-break-apn-m-c80b3b90"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|bad_wifi_calling|break_ap"
        "n_mms_setting|break_app_both_permissions|unseat_sim_card|user_abroad_roaming"
        "_enabled_off[PERSONA:Hard]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-calli"
        "ng-break-apn-m-6e9753f2"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|bad_wifi_calling|break_ap"
        "n_mms_setting|break_app_sms_permission|data_mode_off|data_usage_exceeded|uns"
        "eat_sim_card|user_abroad_roaming_disabled_on[PERSONA:None]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-calli"
        "ng-break-apn-m-be213d0c"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|bad_wifi_calling|break_ap"
        "n_mms_setting|break_app_sms_permission|data_mode_off|data_usage_exceeded|uns"
        "eat_sim_card|user_abroad_roaming_enabled_off[PERSONA:None]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-calli"
        "ng-break-apn-m-b8ed152d"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|bad_wifi_calling|break_ap"
        "n_mms_setting|break_app_storage_permission|data_mode_off|data_usage_exceeded"
        "|unseat_sim_card[PERSONA:Easy]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-calli"
        "ng-break-apn-m-9739cf5a"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|bad_wifi_calling|break_ap"
        "n_mms_setting|break_app_storage_permission|data_mode_off|data_usage_exceeded"
        "|unseat_sim_card|user_abroad_roaming_disabled_off[PERSONA:Easy]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-calli"
        "ng-break-apn-m-e373e1ab"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|bad_wifi_calling|break_ap"
        "n_mms_setting|break_app_storage_permission|data_mode_off|data_usage_exceeded"
        "|unseat_sim_card|user_abroad_roaming_disabled_on[PERSONA:Easy]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-calli"
        "ng-break-apn-m-0df10621"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|bad_wifi_calling|break_ap"
        "n_mms_setting|break_app_storage_permission|data_usage_exceeded|unseat_sim_ca"
        "rd|user_abroad_roaming_disabled_off[PERSONA:Easy]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-calli"
        "ng-break-apn-m-1c60966b"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|bad_wifi_calling|break_ap"
        "p_sms_permission|data_mode_off|data_usage_exceeded|unseat_sim_card|user_abro"
        "ad_roaming_disabled_off[PERSONA:None]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-calli"
        "ng-break-app-s-49c9a04f"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|bad_wifi_calling|break_ap"
        "p_storage_permission|data_mode_off|data_usage_exceeded|unseat_sim_card|user_"
        "abroad_roaming_enabled_off[PERSONA:Hard]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-calli"
        "ng-break-app-s-cc34ec81"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|bad_wifi_calling|break_ap"
        "p_storage_permission|unseat_sim_card[PERSONA:Hard]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-calli"
        "ng-break-app-s-78baa2c0"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|bad_wifi_calling|data_usa"
        "ge_exceeded|unseat_sim_card|user_abroad_roaming_disabled_on[PERSONA:Easy]|te"
        "lecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-calli"
        "ng-data-usage-c3b9d59c"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|break_apn_mms_setting|bre"
        "ak_app_both_permissions|data_mode_off|data_usage_exceeded|user_abroad_roamin"
        "g_enabled_off[PERSONA:None]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-break-apn-mms-"
        "setting-break-7d7632ab"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|break_apn_mms_setting|bre"
        "ak_app_storage_permission[PERSONA:None]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-break-apn-mms-"
        "setting-break-608c63d8"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|break_apn_mms_setting|dat"
        "a_mode_off|unseat_sim_card|user_abroad_roaming_disabled_off[PERSONA:Easy]|te"
        "lecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-break-apn-mms-"
        "setting-data-m-822e9594"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|break_apn_mms_setting|dat"
        "a_usage_exceeded[PERSONA:Hard]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-break-apn-mms-"
        "setting-data-u-41cda113"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|break_app_both_permission"
        "s|data_usage_exceeded|unseat_sim_card|user_abroad_roaming_disabled_on[PERSON"
        "A:Hard]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-break-app-both"
        "-permissions-d-c8505ecd"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|break_app_storage_permiss"
        "ion|data_mode_off|user_abroad_roaming_enabled_off[PERSONA:Easy]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-break-app-stor"
        "age-permission-56391c77"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_network_preference|data_usage_exceeded[PERSO"
        "NA:None]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-data-usage-exc"
        "eeded-persona-none"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_wifi_calling|break_app_both_permissions|data"
        "_mode_off|data_usage_exceeded|unseat_sim_card|user_abroad_roaming_enabled_of"
        "f[PERSONA:None]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-wifi-calling-break-app-both-permi"
        "ssions-data-mo-93616846"
    ),
    (
        "[mms_issue]airplane_mode_on|bad_wifi_calling|user_abroad_roaming_enabled_off"
        "[PERSONA:Easy]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-bad-wifi-calling-user-abroad-roaming-"
        "enabled-off-persona-easy"
    ),
    "[mms_issue]airplane_mode_on|break_app_both_permissions[PERSONA:Hard]|telecom": (
        "telecom-mms-issue-airplane-mode-on-break-app-both-permissions-persona-hard"
    ),
    (
        "[mms_issue]airplane_mode_on|break_app_both_permissions|data_usage_exceeded|u"
        "ser_abroad_roaming_disabled_off[PERSONA:None]|telecom"
    ): (
        "telecom-mms-issue-airplane-mode-on-break-app-both-permissions-data-usage"
        "-exceeded-user-549e03f6"
    ),
    (
        "[mms_issue]bad_network_preference|bad_wifi_calling|break_apn_mms_setting|bre"
        "ak_app_storage_permission|data_mode_off|data_usage_exceeded|unseat_sim_card["
        "PERSONA:Easy]|telecom"
    ): (
        "telecom-mms-issue-bad-network-preference-bad-wifi-calling-break-apn-mms-"
        "setting-break-0beef2c2"
    ),
    (
        "[mms_issue]bad_network_preference|bad_wifi_calling|break_app_both_permission"
        "s|data_usage_exceeded|unseat_sim_card|user_abroad_roaming_disabled_off[PERSO"
        "NA:None]|telecom"
    ): (
        "telecom-mms-issue-bad-network-preference-bad-wifi-calling-break-app-both"
        "-permissions-d-29636e3f"
    ),
    (
        "[mms_issue]bad_network_preference|bad_wifi_calling|break_app_both_permission"
        "s|data_usage_exceeded|user_abroad_roaming_disabled_off[PERSONA:Hard]|telecom"
    ): (
        "telecom-mms-issue-bad-network-preference-bad-wifi-calling-break-app-both"
        "-permissions-d-31441386"
    ),
    (
        "[mms_issue]bad_network_preference|bad_wifi_calling|break_app_sms_permission|"
        "data_mode_off|data_usage_exceeded|unseat_sim_card|user_abroad_roaming_enable"
        "d_off[PERSONA:Easy]|telecom"
    ): (
        "telecom-mms-issue-bad-network-preference-bad-wifi-calling-break-app-sms-"
        "permission-dat-ed577cbd"
    ),
    (
        "[mms_issue]bad_network_preference|bad_wifi_calling|break_app_sms_permission|"
        "data_mode_off|unseat_sim_card|user_abroad_roaming_enabled_off[PERSONA:Hard]|"
        "telecom"
    ): (
        "telecom-mms-issue-bad-network-preference-bad-wifi-calling-break-app-sms-"
        "permission-dat-8218f8de"
    ),
    (
        "[mms_issue]bad_network_preference|break_app_both_permissions[PERSONA:Easy]|t"
        "elecom"
    ): (
        "telecom-mms-issue-bad-network-preference-break-app-both-permissions-pers"
        "ona-easy"
    ),
    (
        "[mms_issue]bad_network_preference|break_app_sms_permission|data_mode_off|dat"
        "a_usage_exceeded|user_abroad_roaming_enabled_off[PERSONA:None]|telecom"
    ): (
        "telecom-mms-issue-bad-network-preference-break-app-sms-permission-data-m"
        "ode-off-data-u-ce177279"
    ),
    (
        "[mms_issue]bad_network_preference|break_app_sms_permission|user_abroad_roami"
        "ng_disabled_on[PERSONA:Hard]|telecom"
    ): (
        "telecom-mms-issue-bad-network-preference-break-app-sms-permission-user-a"
        "broad-roaming-ec4ce0ff"
    ),
    (
        "[mms_issue]bad_network_preference|data_mode_off|user_abroad_roaming_disabled"
        "_on[PERSONA:None]|telecom"
    ): (
        "telecom-mms-issue-bad-network-preference-data-mode-off-user-abroad-roami"
        "ng-disabled-on-c3265181"
    ),
    (
        "[mms_issue]bad_network_preference|user_abroad_roaming_disabled_off[PERSONA:N"
        "one]|telecom"
    ): (
        "telecom-mms-issue-bad-network-preference-user-abroad-roaming-disabled-of"
        "f-persona-none"
    ),
    (
        "[mms_issue]bad_network_preference|user_abroad_roaming_disabled_on[PERSONA:No"
        "ne]|telecom"
    ): (
        "telecom-mms-issue-bad-network-preference-user-abroad-roaming-disabled-on"
        "-persona-none"
    ),
    (
        "[mms_issue]bad_wifi_calling|break_apn_mms_setting|break_app_both_permissions"
        "|data_mode_off|data_usage_exceeded|user_abroad_roaming_disabled_off[PERSONA:"
        "None]|telecom"
    ): (
        "telecom-mms-issue-bad-wifi-calling-break-apn-mms-setting-break-app-both-"
        "permissions-da-fa31eb71"
    ),
    (
        "[mms_issue]bad_wifi_calling|break_apn_mms_setting|break_app_sms_permission|d"
        "ata_usage_exceeded[PERSONA:Hard]|telecom"
    ): (
        "telecom-mms-issue-bad-wifi-calling-break-apn-mms-setting-break-app-sms-p"
        "ermission-data-b5d5f03c"
    ),
    (
        "[mms_issue]bad_wifi_calling|break_apn_mms_setting|data_mode_off|data_usage_e"
        "xceeded|unseat_sim_card[PERSONA:None]|telecom"
    ): (
        "telecom-mms-issue-bad-wifi-calling-break-apn-mms-setting-data-mode-off-d"
        "ata-usage-exce-7c7077dd"
    ),
    (
        "[mms_issue]bad_wifi_calling|break_apn_mms_setting|unseat_sim_card|user_abroa"
        "d_roaming_enabled_off[PERSONA:Easy]|telecom"
    ): (
        "telecom-mms-issue-bad-wifi-calling-break-apn-mms-setting-unseat-sim-card"
        "-user-abroad-r-4cfaaa87"
    ),
    (
        "[mms_issue]bad_wifi_calling|data_mode_off|data_usage_exceeded[PERSONA:Easy]|"
        "telecom"
    ): (
        "telecom-mms-issue-bad-wifi-calling-data-mode-off-data-usage-exceeded-per"
        "sona-easy"
    ),
    (
        "[mms_issue]break_apn_mms_setting|data_mode_off|data_usage_exceeded|user_abro"
        "ad_roaming_disabled_on[PERSONA:Hard]|telecom"
    ): (
        "telecom-mms-issue-break-apn-mms-setting-data-mode-off-data-usage-exceede"
        "d-user-abroad-5d04b4d3"
    ),
    (
        "[mms_issue]break_apn_mms_setting|data_mode_off|user_abroad_roaming_disabled_"
        "on[PERSONA:Hard]|telecom"
    ): (
        "telecom-mms-issue-break-apn-mms-setting-data-mode-off-user-abroad-roamin"
        "g-disabled-on-07f2eaea"
    ),
    (
        "[mms_issue]break_apn_mms_setting|user_abroad_roaming_enabled_off[PERSONA:Har"
        "d]|telecom"
    ): (
        "telecom-mms-issue-break-apn-mms-setting-user-abroad-roaming-enabled-off-"
        "persona-hard"
    ),
    (
        "[mms_issue]break_app_both_permissions|data_usage_exceeded[PERSONA:Hard]|tele"
        "com"
    ): (
        "telecom-mms-issue-break-app-both-permissions-data-usage-exceeded-persona-hard"
    ),
    (
        "[mms_issue]break_app_both_permissions|unseat_sim_card|user_abroad_roaming_di"
        "sabled_on[PERSONA:Hard]|telecom"
    ): (
        "telecom-mms-issue-break-app-both-permissions-unseat-sim-card-user-abroad"
        "-roaming-disab-655bfdbf"
    ),
    "[mms_issue]break_app_sms_permission|data_mode_off[PERSONA:None]|telecom": "telecom-mms-issue-break-app-sms-permission-data-mode-off-persona-none",
    (
        "[mms_issue]break_app_sms_permission|data_usage_exceeded|user_abroad_roaming_"
        "disabled_on[PERSONA:None]|telecom"
    ): (
        "telecom-mms-issue-break-app-sms-permission-data-usage-exceeded-user-abro"
        "ad-roaming-dis-0dd3c66b"
    ),
    (
        "[mms_issue]break_app_storage_permission|data_usage_exceeded[PERSONA:Easy]|te"
        "lecom"
    ): (
        "telecom-mms-issue-break-app-storage-permission-data-usage-exceeded-perso"
        "na-easy"
    ),
    (
        "[mms_issue]break_app_storage_permission|unseat_sim_card|user_abroad_roaming_"
        "disabled_on[PERSONA:Easy]|telecom"
    ): (
        "telecom-mms-issue-break-app-storage-permission-unseat-sim-card-user-abro"
        "ad-roaming-dis-ed239197"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference[PERSONA:Hard]|tel"
        "ecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-persona-hard"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference|bad_vpn|data_mode"
        "_off|data_saver_mode_on|data_usage_exceeded|user_abroad_roaming_disabled_off"
        "[PERSONA:Hard]|telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-bad-vp"
        "n-data-mode-of-f1a8684d"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference|bad_vpn|data_mode"
        "_off|data_saver_mode_on|data_usage_exceeded|user_abroad_roaming_disabled_on["
        "PERSONA:None]|telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-bad-vp"
        "n-data-mode-of-f7ba9457"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference|bad_vpn|data_mode"
        "_off|data_saver_mode_on|data_usage_exceeded|user_abroad_roaming_enabled_off["
        "PERSONA:Easy]|telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-bad-vp"
        "n-data-mode-of-fd39c216"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference|bad_vpn|data_mode"
        "_off|data_saver_mode_on|user_abroad_roaming_disabled_off[PERSONA:Hard]|telec"
        "om"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-bad-vp"
        "n-data-mode-of-95004daa"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference|bad_vpn|data_mode"
        "_off|data_usage_exceeded|user_abroad_roaming_enabled_off[PERSONA:Easy]|telec"
        "om"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-bad-vp"
        "n-data-mode-of-1dc6a4a0"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference|bad_vpn|data_save"
        "r_mode_on|data_usage_exceeded|user_abroad_roaming_enabled_off[PERSONA:None]|"
        "telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-bad-vp"
        "n-data-saver-m-8273f61b"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference|bad_vpn|data_save"
        "r_mode_on|user_abroad_roaming_disabled_on[PERSONA:Easy]|telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-bad-vp"
        "n-data-saver-m-5d543903"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference|data_mode_off|dat"
        "a_saver_mode_on[PERSONA:Hard]|telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-data-m"
        "ode-off-data-s-10d66513"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference|data_mode_off|dat"
        "a_saver_mode_on|data_usage_exceeded|user_abroad_roaming_disabled_on[PERSONA:"
        "None]|telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-data-m"
        "ode-off-data-s-d4120049"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference|data_mode_off|dat"
        "a_usage_exceeded|user_abroad_roaming_disabled_on[PERSONA:None]|telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-data-m"
        "ode-off-data-u-8b01160a"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference|data_mode_off|use"
        "r_abroad_roaming_disabled_on[PERSONA:Hard]|telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-data-m"
        "ode-off-user-a-1f239360"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference|data_saver_mode_o"
        "n|data_usage_exceeded|user_abroad_roaming_disabled_off[PERSONA:None]|telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-data-s"
        "aver-mode-on-d-6f4af64b"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference|data_usage_exceed"
        "ed|user_abroad_roaming_disabled_off[PERSONA:Easy]|telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-data-u"
        "sage-exceeded-63f7dd5e"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|bad_network_preference|user_abroad_roami"
        "ng_enabled_off[PERSONA:Easy]|telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-bad-network-preference-user-a"
        "broad-roaming-d5c35bcd"
    ),
    "[mobile_data_issue]airplane_mode_on|data_mode_off[PERSONA:None]|telecom": "telecom-mobile-data-issue-airplane-mode-on-data-mode-off-persona-none",
    (
        "[mobile_data_issue]airplane_mode_on|data_mode_off|data_saver_mode_on|data_us"
        "age_exceeded|user_abroad_roaming_enabled_off[PERSONA:Hard]|telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-data-mode-off-data-saver-mode"
        "-on-data-usage-054a38a4"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|data_saver_mode_on|user_abroad_roaming_d"
        "isabled_on[PERSONA:None]|telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-data-saver-mode-on-user-abroa"
        "d-roaming-disa-757371ff"
    ),
    (
        "[mobile_data_issue]airplane_mode_on|user_abroad_roaming_enabled_off[PERSONA:"
        "None]|telecom"
    ): (
        "telecom-mobile-data-issue-airplane-mode-on-user-abroad-roaming-enabled-o"
        "ff-persona-none"
    ),
    (
        "[mobile_data_issue]bad_network_preference|bad_vpn|data_mode_off|data_saver_m"
        "ode_on[PERSONA:None]|telecom"
    ): (
        "telecom-mobile-data-issue-bad-network-preference-bad-vpn-data-mode-off-d"
        "ata-saver-mode-bd341944"
    ),
    (
        "[mobile_data_issue]bad_network_preference|bad_vpn|data_mode_off|data_saver_m"
        "ode_on|data_usage_exceeded|user_abroad_roaming_enabled_off[PERSONA:Easy]|tel"
        "ecom"
    ): (
        "telecom-mobile-data-issue-bad-network-preference-bad-vpn-data-mode-off-d"
        "ata-saver-mode-5eebb3e9"
    ),
    (
        "[mobile_data_issue]bad_network_preference|bad_vpn|data_saver_mode_on|data_us"
        "age_exceeded|user_abroad_roaming_disabled_off[PERSONA:Easy]|telecom"
    ): (
        "telecom-mobile-data-issue-bad-network-preference-bad-vpn-data-saver-mode"
        "-on-data-usage-6dc4e9aa"
    ),
    (
        "[mobile_data_issue]bad_network_preference|bad_vpn|data_usage_exceeded|user_a"
        "broad_roaming_disabled_off[PERSONA:Easy]|telecom"
    ): (
        "telecom-mobile-data-issue-bad-network-preference-bad-vpn-data-usage-exce"
        "eded-user-abro-2d1e64c6"
    ),
    (
        "[mobile_data_issue]bad_network_preference|bad_vpn|user_abroad_roaming_disabl"
        "ed_off[PERSONA:Hard]|telecom"
    ): (
        "telecom-mobile-data-issue-bad-network-preference-bad-vpn-user-abroad-roa"
        "ming-disabled-ed086e29"
    ),
    (
        "[mobile_data_issue]bad_network_preference|bad_vpn|user_abroad_roaming_disabl"
        "ed_on[PERSONA:None]|telecom"
    ): (
        "telecom-mobile-data-issue-bad-network-preference-bad-vpn-user-abroad-roa"
        "ming-disabled-e0e43710"
    ),
    (
        "[mobile_data_issue]bad_network_preference|bad_vpn|user_abroad_roaming_enable"
        "d_off[PERSONA:Easy]|telecom"
    ): (
        "telecom-mobile-data-issue-bad-network-preference-bad-vpn-user-abroad-roa"
        "ming-enabled-o-180553fb"
    ),
    (
        "[mobile_data_issue]bad_network_preference|data_mode_off|data_saver_mode_on|d"
        "ata_usage_exceeded|user_abroad_roaming_disabled_off[PERSONA:Easy]|telecom"
    ): (
        "telecom-mobile-data-issue-bad-network-preference-data-mode-off-data-save"
        "r-mode-on-data-e302531b"
    ),
    (
        "[mobile_data_issue]bad_network_preference|data_saver_mode_on|data_usage_exce"
        "eded[PERSONA:Hard]|telecom"
    ): (
        "telecom-mobile-data-issue-bad-network-preference-data-saver-mode-on-data"
        "-usage-exceede-4eb71138"
    ),
    (
        "[mobile_data_issue]bad_network_preference|user_abroad_roaming_enabled_off[PE"
        "RSONA:Hard]|telecom"
    ): (
        "telecom-mobile-data-issue-bad-network-preference-user-abroad-roaming-ena"
        "bled-off-persona-hard"
    ),
    (
        "[mobile_data_issue]bad_vpn|data_mode_off|data_usage_exceeded|user_abroad_roa"
        "ming_disabled_off[PERSONA:None]|telecom"
    ): (
        "telecom-mobile-data-issue-bad-vpn-data-mode-off-data-usage-exceeded-user"
        "-abroad-roamin-0b9d2c4c"
    ),
    (
        "[mobile_data_issue]bad_vpn|data_saver_mode_on|user_abroad_roaming_disabled_o"
        "n[PERSONA:None]|telecom"
    ): (
        "telecom-mobile-data-issue-bad-vpn-data-saver-mode-on-user-abroad-roaming"
        "-disabled-on-p-0cafd6b8"
    ),
    "[mobile_data_issue]data_mode_off|data_usage_exceeded[PERSONA:None]|telecom": "telecom-mobile-data-issue-data-mode-off-data-usage-exceeded-persona-none",
    (
        "[mobile_data_issue]data_mode_off|data_usage_exceeded|user_abroad_roaming_dis"
        "abled_off[PERSONA:Hard]|telecom"
    ): (
        "telecom-mobile-data-issue-data-mode-off-data-usage-exceeded-user-abroad-"
        "roaming-disabl-f5fb77ce"
    ),
    (
        "[mobile_data_issue]data_saver_mode_on|data_usage_exceeded[PERSONA:Easy]|tele"
        "com"
    ): (
        "telecom-mobile-data-issue-data-saver-mode-on-data-usage-exceeded-persona-easy"
    ),
    (
        "[mobile_data_issue]data_saver_mode_on|user_abroad_roaming_enabled_off[PERSON"
        "A:Easy]|telecom"
    ): (
        "telecom-mobile-data-issue-data-saver-mode-on-user-abroad-roaming-enabled"
        "-off-persona-easy"
    ),
    (
        "[mobile_data_issue]data_usage_exceeded|user_abroad_roaming_enabled_off[PERSO"
        "NA:Easy]|telecom"
    ): (
        "telecom-mobile-data-issue-data-usage-exceeded-user-abroad-roaming-enable"
        "d-off-persona-easy"
    ),
    "[service_issue]airplane_mode_on|break_apn_settings[PERSONA:Hard]|telecom": "telecom-service-issue-airplane-mode-on-break-apn-settings-persona-hard",
    (
        "[service_issue]airplane_mode_on|break_apn_settings|contract_end_suspension|l"
        "ock_sim_card_pin[PERSONA:None]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-break-apn-settings-contract-end-s"
        "uspension-lock-79cc813a"
    ),
    (
        "[service_issue]airplane_mode_on|break_apn_settings|contract_end_suspension|l"
        "ock_sim_card_pin|unseat_sim_card[PERSONA:Easy]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-break-apn-settings-contract-end-s"
        "uspension-lock-bfcc0ec9"
    ),
    (
        "[service_issue]airplane_mode_on|break_apn_settings|contract_end_suspension|u"
        "nseat_sim_card[PERSONA:Easy]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-break-apn-settings-contract-end-s"
        "uspension-unse-972b9d21"
    ),
    (
        "[service_issue]airplane_mode_on|break_apn_settings|lock_sim_card_pin[PERSONA"
        ":None]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-break-apn-settings-lock-sim-card-"
        "pin-persona-none"
    ),
    (
        "[service_issue]airplane_mode_on|break_apn_settings|lock_sim_card_pin|overdue"
        "_bill_suspension[PERSONA:Hard]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-break-apn-settings-lock-sim-card-"
        "pin-overdue-bi-fe4e2036"
    ),
    (
        "[service_issue]airplane_mode_on|break_apn_settings|lock_sim_card_pin|overdue"
        "_bill_suspension|unseat_sim_card[PERSONA:None]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-break-apn-settings-lock-sim-card-"
        "pin-overdue-bi-dbd28892"
    ),
    (
        "[service_issue]airplane_mode_on|break_apn_settings|lock_sim_card_pin|unseat_"
        "sim_card[PERSONA:None]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-break-apn-settings-lock-sim-card-"
        "pin-unseat-sim-a86fe3a7"
    ),
    (
        "[service_issue]airplane_mode_on|break_apn_settings|overdue_bill_suspension[P"
        "ERSONA:None]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-break-apn-settings-overdue-bill-s"
        "uspension-persona-none"
    ),
    (
        "[service_issue]airplane_mode_on|break_apn_settings|overdue_bill_suspension|u"
        "nseat_sim_card[PERSONA:None]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-break-apn-settings-overdue-bill-s"
        "uspension-unse-c275d4e0"
    ),
    (
        "[service_issue]airplane_mode_on|break_apn_settings|unseat_sim_card[PERSONA:N"
        "one]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-break-apn-settings-unseat-sim-car"
        "d-persona-none"
    ),
    (
        "[service_issue]airplane_mode_on|contract_end_suspension|lock_sim_card_pin|un"
        "seat_sim_card[PERSONA:Hard]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-contract-end-suspension-lock-sim-"
        "card-pin-unsea-a2678527"
    ),
    "[service_issue]airplane_mode_on|lock_sim_card_pin[PERSONA:Easy]|telecom": "telecom-service-issue-airplane-mode-on-lock-sim-card-pin-persona-easy",
    (
        "[service_issue]airplane_mode_on|lock_sim_card_pin|overdue_bill_suspension[PE"
        "RSONA:Easy]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-lock-sim-card-pin-overdue-bill-su"
        "spension-persona-easy"
    ),
    (
        "[service_issue]airplane_mode_on|lock_sim_card_pin|overdue_bill_suspension|un"
        "seat_sim_card[PERSONA:Easy]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-lock-sim-card-pin-overdue-bill-su"
        "spension-unsea-c2ffb5c3"
    ),
    (
        "[service_issue]airplane_mode_on|lock_sim_card_pin|unseat_sim_card[PERSONA:Ha"
        "rd]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-lock-sim-card-pin-unseat-sim-card"
        "-persona-hard"
    ),
    ("[service_issue]airplane_mode_on|overdue_bill_suspension[PERSONA:None]|telecom"): (
        "telecom-service-issue-airplane-mode-on-overdue-bill-suspension-persona-none"
    ),
    (
        "[service_issue]airplane_mode_on|overdue_bill_suspension|unseat_sim_card[PERS"
        "ONA:Easy]|telecom"
    ): (
        "telecom-service-issue-airplane-mode-on-overdue-bill-suspension-unseat-si"
        "m-card-persona-easy"
    ),
    "[service_issue]airplane_mode_on|unseat_sim_card[PERSONA:None]|telecom": "telecom-service-issue-airplane-mode-on-unseat-sim-card-persona-none",
    (
        "[service_issue]break_apn_settings|contract_end_suspension|lock_sim_card_pin["
        "PERSONA:Hard]|telecom"
    ): (
        "telecom-service-issue-break-apn-settings-contract-end-suspension-lock-si"
        "m-card-pin-persona-hard"
    ),
    (
        "[service_issue]break_apn_settings|contract_end_suspension|lock_sim_card_pin|"
        "unseat_sim_card[PERSONA:Hard]|telecom"
    ): (
        "telecom-service-issue-break-apn-settings-contract-end-suspension-lock-si"
        "m-card-pin-uns-2340687e"
    ),
    "[service_issue]break_apn_settings|lock_sim_card_pin[PERSONA:None]|telecom": "telecom-service-issue-break-apn-settings-lock-sim-card-pin-persona-none",
    (
        "[service_issue]break_apn_settings|lock_sim_card_pin|overdue_bill_suspension["
        "PERSONA:Easy]|telecom"
    ): (
        "telecom-service-issue-break-apn-settings-lock-sim-card-pin-overdue-bill-"
        "suspension-persona-easy"
    ),
    (
        "[service_issue]break_apn_settings|lock_sim_card_pin|overdue_bill_suspension|"
        "unseat_sim_card[PERSONA:Easy]|telecom"
    ): (
        "telecom-service-issue-break-apn-settings-lock-sim-card-pin-overdue-bill-"
        "suspension-uns-001509ba"
    ),
    (
        "[service_issue]break_apn_settings|overdue_bill_suspension|unseat_sim_card[PE"
        "RSONA:Hard]|telecom"
    ): (
        "telecom-service-issue-break-apn-settings-overdue-bill-suspension-unseat-"
        "sim-card-persona-hard"
    ),
    (
        "[service_issue]contract_end_suspension|lock_sim_card_pin[PERSONA:Hard]|telecom"
    ): ("telecom-service-issue-contract-end-suspension-lock-sim-card-pin-persona-hard"),
    "[service_issue]contract_end_suspension|unseat_sim_card[PERSONA:Hard]|telecom": (
        "telecom-service-issue-contract-end-suspension-unseat-sim-card-persona-hard"
    ),
    (
        "[service_issue]lock_sim_card_pin|overdue_bill_suspension[PERSONA:Easy]|telecom"
    ): ("telecom-service-issue-lock-sim-card-pin-overdue-bill-suspension-persona-easy"),
    "[service_issue]overdue_bill_suspension|unseat_sim_card[PERSONA:Easy]|telecom": (
        "telecom-service-issue-overdue-bill-suspension-unseat-sim-card-persona-easy"
    ),
}
