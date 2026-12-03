"""Local portfolio dashboard. Only saved, sanitized project metadata is read."""

import json
from pathlib import Path
import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parent
data = json.loads((ROOT / "data/dashboard.json").read_text(encoding="utf-8"))
st.set_page_config(page_title="Kaspi Store Manager · PM", layout="wide")
st.title("Kaspi Store Manager")
st.caption(
    "Портфель и статус PM · срез issues 01.12.2026 · отчётный период 24–30.11.2026"
)
st.warning(
    "M3 открыт; PR #74 открыт. Прогноз задержки на 4 недели — учебный сценарий. Финансового факта и нового production-наблюдения нет."
)
overview, flow, dora, portfolio, budget, risks = st.tabs(
    ["Вехи и зависимости", "Поток", "DORA", "WSJF", "Бюджет и решения", "Риски"]
)

with overview:
    cols = st.columns(3)
    for col, m in zip(cols, data["milestones"]):
        with col:
            st.subheader(m["name"])
            st.write("Закрыта" if m["state"] == "closed" else "Открыта")
            st.caption("План: " + m["plan"])
            st.caption("Закрытие issue: " + (m["closed_at"] or "не зафиксировано"))
            st.link_button("Карточка вехи", m["url"])
    st.progress(
        sum(m["state"] == "closed" for m in data["milestones"])
        / len(data["milestones"])
    )
    st.caption(
        "2 из 3 карточек вех закрыты (66,7%). Это доля закрытых вех, а не процент готовности всего продукта."
    )
    st.subheader("Зависимости")
    st.dataframe(
        pd.DataFrame(data["dependencies"])[["id", "title", "state", "note", "url"]],
        hide_index=True,
        width="stretch",
    )
    st.info(
        "В #25 сохранилась метка pending, но issue закрыт и текст фиксирует Confirmed. Статус зависимости берётся из решения и состояния issue. #23 открыт в main; возможности интеграционной ветки не считаются выпущенными."
    )
    st.link_button(
        "Интеграционный PR #74 — ещё не слит",
        "https://github.com/Ybuuc/kaspi-store-manager/pull/74",
    )

with flow:
    st.subheader("Два фактических учебных спринта")
    idx = st.selectbox("Спринт", [0, 1], format_func=lambda x: f"Спринт {x + 1}")
    f = data["flow"][idx]
    st.caption(
        f"{f['start']} … {f['end']} · конец исключён · исходный снимок 01.11.2026"
    )
    cols = st.columns(4)
    for c, label, value in zip(
        cols,
        [
            "Throughput, task-issue",
            "Средний cycle time, дни",
            "p85, дни",
            "Peak WIP / лимит",
        ],
        [
            str(f["throughput"]),
            f"{f['mean_days']:.4f}",
            f"{f['p85_days']:.4f}",
            f"{f['peak_wip']} / {f['wip_limit']}",
        ],
    ):
        c.metric(label, value)
    st.bar_chart(
        pd.DataFrame(
            {
                "Спринт": ["1", "2"],
                "Done task-issue": [r["throughput"] for r in data["flow"]],
            }
        ).set_index("Спринт")
    )
    st.warning(
        "Спринт 2 длился 16,5 минуты и состоял из QA-задач. Разница 9 → 3 и 0,2946 → 0,0030 дня не доказывает изменение производительности. В первом спринте peak WIP 9 при лимите 2 — нарушение процесса. PR и task-issue — разные единицы."
    )
    with st.expander("Метод и первичный источник"):
        st.write(
            "Cycle time: первый In Progress → Done, календарные дни. p85: nearest rank. Включены только task-issue. Throughput — число Done в [start,end)."
        )
        st.caption(
            "lz14/sources/flow-raw.json; расчёт sources/flow_metrics.py; SHA-256 источника в manifest.json."
        )

with dora:
    d = data["dora"]
    st.subheader("DORA по сохранённому окну наблюдения")
    st.caption(
        d["start"] + " … " + d["end"] + " · исторический baseline, не отчёт за ноябрь"
    )
    cols = st.columns(4)
    for col, label, value in zip(
        cols,
        [
            "Deployment frequency",
            "Lead time for changes",
            "Change failure rate",
            "MTTR",
        ],
        ["0 / день", "N/A", "N/A", "N/A"],
    ):
        col.metric(label, value)
    st.write(
        "В сохранённом окне зарегистрировано 0 production-deployments. Для lead time нет доставок и baseline, для CFR/MTTR нет полного реестра инцидентов. Пропуски не заменяются нулями."
    )
    st.caption(
        "CI success 112/115 = 97,39% и медиана PR-cycle 0,0161 ч — вспомогательные показатели, не DORA."
    )
    st.info(
        "Учебная тренировка 503 и восстановление не являются production-инцидентом. Для обновления начать реестр environment, deployed SHA, времени доставки, отказа и восстановления; затем запустить tools/dora.py в проекте."
    )

with portfolio:
    st.subheader("WSJF · 10 инициатив")
    st.caption(
        "Баллы — учебные экспертные оценки. CoD = BV + TC + RR. WSJF = CoD / Size. Доступные баллы: 1, 2, 3, 5, 8, 13."
    )
    inp = pd.DataFrame(data["portfolio"]).sort_values("id")[
        [
            "id",
            "initiative",
            "business_value",
            "time_criticality",
            "risk_reduction",
            "job_size",
            "source",
        ]
    ]
    edited = st.data_editor(
        inp,
        hide_index=True,
        disabled=["id", "initiative", "source"],
        key="wsjf_inputs",
        width="stretch",
    )
    scores = ["business_value", "time_criticality", "risk_reduction", "job_size"]
    if not edited[scores].isin([1, 2, 3, 5, 8, 13]).all().all():
        st.error(
            "Исправьте баллы: нужны числа 1, 2, 3, 5, 8 или 13. Результат при неверных вводах не рассчитывается."
        )
    else:
        result = edited.copy()
        result["CoD"] = result[scores[:3]].sum(axis=1)
        result["WSJF"] = result["CoD"] / result["job_size"]
        result = result.sort_values(
            ["WSJF", "time_criticality", "risk_reduction", "id"],
            ascending=[False, False, False, True],
        )
        result.insert(0, "Место", range(1, len(result) + 1))
        st.dataframe(result, hide_index=True, width="stretch")
        st.bar_chart(result.set_index("id")["WSJF"])
        st.download_button(
            "Скачать текущий расчёт CSV",
            result.to_csv(index=False).encode("utf-8-sig"),
            "wsjf-current.csv",
            "text/csv",
        )
    st.caption(
        "Приоритет не снимает технические зависимости. I03, I04 и независимый UAT обязательны перед выпуском. Правки в интерфейсе не изменяют исходные JSON."
    )

with budget:
    b = data["budget"]
    st.subheader("Бюджет внедрения")
    cols = st.columns(3)
    cols[0].metric("Базовая оценка, KZT", f"{b['bac']:,}")
    cols[1].metric("Фактический расход", "N/A")
    cols[2].metric("Модель к дате, KZT", f"{b['model_to_date_cost']:,}")
    st.caption(b["note"])
    st.dataframe(
        pd.DataFrame(data["scenarios"])[
            ["id", "name", "date", "delay_weeks", "added_cost", "eac", "scope"]
        ],
        hide_index=True,
        width="stretch",
    )
    st.subheader("Проверить стоимость дополнительной работы")
    hours = st.slider("Дополнительные человеко-часы сверх базы", 0, 40, 16)
    st.metric("EAC сценария, KZT", f"{b['bac'] + hours * b['rate']:,}")
    st.caption(
        "EAC = 160 000 + доп. часы × 2 500. Изменение часов само по себе не доказывает изменение календарного срока."
    )

with risks:
    st.subheader("Топ рисков")
    st.caption(
        "P: 1–5, I: 1–5, оценка=P×I. Оценки риска — экспертные, состояния issues — факты снимка."
    )
    st.dataframe(pd.DataFrame(data["risks"]), hide_index=True, width="stretch")
    st.success(
        "#69 закрыт: повтор 200 VU × 30 с дал p95 22,4 мс и 0% HTTP errors на прежнем CI-демо. Это не подтверждает NFR нового кандидата PR #74."
    )
    st.caption(
        "Источники: lz14/evidence/current-issues.json, issue-comments.json, pr74.json. Владельцы для новых действий указаны по ролям и требуют распределения."
    )

st.divider()
st.caption(
    "Данные магазина, токены, рабочие базы, XML и приватные логи не используются. Источники и даты входят в комплект; lz14/manifest.json содержит контрольные суммы."
)
