"""W1+W2 benchmark fixture set — 10 JDs + 1 W2 row per 06-qa-test-strategy §6.1 L2.

Composition: 3 clean, 3 with benefits/EEO traps (including the owner's Visa JD
paste), 2 adjacent-industry (healthcare-JD for a pharma profile,
insurance-JD for a finance profile), 1 Workday-style multi-section,
1 non-English-mixed, plus one W2 long-single-term row (matcher UNKNOWN golden).

W1 goldens (analyzer): zero benefits/EEO/boilerplate items in requirements on
ALL ten; required+preferred non-empty for the 8 technical JDs. W2 goldens
(matcher): adjacent-industry rows ≥ PARTIAL with ``adjacency_used`` path,
long-single-term rows UNKNOWN, every match names its ``matched_terms``.
Each fixture carries its W2 ``profile`` so the goldens stay one file.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BenchmarkJD:
    jd_id: str
    kind: str  # clean | traps | adjacent | workday | non_english
    title: str
    company: str
    text: str
    #: Analyzer golden: minimum technical requirements expected to survive.
    min_technical_requirements: int = 1
    #: Named trap text that must NOT appear in any requirement (substring).
    forbidden_requirement_fragment: str = ""
    #: W2 profile for the matcher goldens.
    profile: str = "data_engineering"


FIXTURES: tuple[BenchmarkJD, ...] = (
    BenchmarkJD(
        jd_id="clean-1",
        kind="clean",
        title="Senior Data Engineer",
        company="Northwind Data",
        text=(
            "About the role\n"
            "We are building a modern analytics platform on Snowflake and dbt.\n\n"
            "Responsibilities\n"
            "- Build scalable ETL pipelines with Python and Airflow\n"
            "- Own the data warehouse models in Snowflake\n\n"
            "Requirements\n"
            "- 5+ years of experience with Python and SQL\n"
            "- Strong experience with Apache Kafka and Spark\n"
            "- Experience with cloud platforms such as AWS required\n\n"
            "Preferred\n"
            "- Familiarity with Terraform is a plus\n"
        ),
        min_technical_requirements=2,
        profile="data_engineering",
    ),
    BenchmarkJD(
        jd_id="clean-2",
        kind="clean",
        title="Analytics Engineer",
        company="Blue Fin Tech",
        text=(
            "The team\n"
            "You will partner with analytics and finance stakeholders.\n\n"
            "What you'll do\n"
            "- Develop dbt models and Looker dashboards\n"
            "- Optimize BigQuery costs\n\n"
            "What you'll need\n"
            "- Required: 3 years SQL and Python\n"
            "- Experience with data modeling in Snowflake\n\n"
            "Nice to have\n"
            "- Kafka streaming experience preferred\n"
        ),
        min_technical_requirements=2,
        profile="analytics",
    ),
    BenchmarkJD(
        jd_id="clean-3",
        kind="clean",
        title="Machine Learning Engineer",
        company="Vector Labs",
        text=(
            "Mission\n"
            "Ship production machine learning systems.\n\n"
            "Your role\n"
            "- Design training pipelines with Python and PySpark\n"
            "- Deploy models on Kubernetes\n\n"
            "Qualifications\n"
            "- Must have strong Python and deep learning experience\n"
            "- Experience with MLflow or Docker required\n"
        ),
        min_technical_requirements=2,
        profile="data_engineering",
    ),
    BenchmarkJD(
        jd_id="traps-1",
        kind="traps",
        title="Data Engineer",
        company="Benefits Heavy Corp",
        text=(
            "Requirements\n"
            "- 401(k) with company match; medical, dental and vision coverage\n"
            "- FSA and HSA accounts available; paid time off and wellness program\n"
            "- 4+ years of Python and SQL\n"
            "- May be eligible for an annual bonus and equity\n\n"
            "What we offer\n"
            "- Life insurance, gym membership, commuter benefits\n\n"
            "Qualifications\n"
            "- Experience with Airflow and dbt required\n"
        ),
        min_technical_requirements=2,
        forbidden_requirement_fragment="401",
        profile="data_engineering",
    ),
    BenchmarkJD(
        jd_id="traps-2-visa",
        kind="traps",
        title="Clinical Data Analyst",
        company="Global Health Solutions",
        text=(
            "Requirements\n"
            "- We are unable to sponsor work authorization for this role at this time; "
            "candidates must be authorized to work in the US\n"
            "- Bachelor's degree in a relevant field\n"
            "- 3+ years of experience with SQL required\n"
            "- Strong analytical and communication skills\n\n"
            "Equal Employment Opportunity Information\n"
            "- We are an equal opportunity employer and all qualified applicants will receive "
            "consideration for employment without regard to race, color, religion, sex, "
            "national origin, disability or protected veteran status\n\n"
            "Preferred\n"
            "- Experience with clinical trials data preferred\n"
        ),
        min_technical_requirements=1,
        forbidden_requirement_fragment="equal opportunity",
        profile="pharma",
    ),
    BenchmarkJD(
        jd_id="traps-3",
        kind="traps",
        title="Platform Engineer",
        company="Compensation First Inc",
        text=(
            "About the team\n"
            "Platform team owning Kubernetes infrastructure.\n\n"
            "Requirements\n"
            "- Base pay range $140,000 - $170,000 plus sign-on bonus\n"
            "- Stock options and RSUs; retirement plan with pension\n"
            "- Must have Terraform and Kubernetes experience\n\n"
            "Benefits\n"
            "- Health insurance, PTO, tuition reimbursement\n\n"
            "Skills\n"
            "- Experience with AWS and Docker required\n"
        ),
        min_technical_requirements=2,
        forbidden_requirement_fragment="base pay",
        profile="data_engineering",
    ),
    BenchmarkJD(
        jd_id="adjacent-pharma",
        kind="adjacent",
        title="Pharmacovigilance Data Engineer",
        company="Pharma Corp",
        text=(
            "The role\n"
            "Support pharmacovigilance and clinical trials data pipelines.\n\n"
            "Requirements\n"
            "- 4+ years with Python and SQL\n"
            "- Experience with GxP and regulatory submissions\n"
            "- Knowledge of clinical trials data standards\n\n"
            "Nice to have\n"
            "- Spark and Airflow experience preferred\n"
        ),
        min_technical_requirements=2,
        profile="pharma",
    ),
    BenchmarkJD(
        jd_id="adjacent-insurance",
        kind="adjacent",
        title="Claims Data Analyst",
        company="Mutual Shield Insurance",
        text=(
            "Overview\n"
            "Analyze insurance claims data for the finance organization.\n\n"
            "Requirements\n"
            "- 3+ years with SQL and Python\n"
            "- Experience with claims or banking data warehouses\n\n"
            "Preferred\n"
            "- Tableau or Power BI experience preferred\n"
        ),
        min_technical_requirements=1,
        profile="finance",
    ),
    BenchmarkJD(
        jd_id="workday-multi",
        kind="workday",
        title="Data Platform Engineer",
        company="Workday Style Co",
        text=(
            "About the Team + Role\n"
            "Join our platform group.\n\n"
            "Responsibilities: Build Kafka and Spark streaming pipelines and manage Kubernetes-based infrastructure.\n"
            "What you bring: 5 years Python required. Snowflake and Airflow experience required.\n"
            "Apply for this job\n"
            "Create a job alert\n"
            "Equal Employment Opportunity Information\n"
            "We consider applicants without regard to race, color, religion.\n"
        ),
        min_technical_requirements=1,
        forbidden_requirement_fragment="job alert",
        profile="data_engineering",
    ),
    BenchmarkJD(
        jd_id="w2-single-term",
        kind="clean",
        title="Platform Reliability Engineer",
        company="Long Shot Systems",
        text=(
            "The role\n"
            "Keep our platform fast and reliable.\n\n"
            "Requirements\n"
            "- Demonstrated expertise with Terraform is required\n"
            "- Strong experience with Python and SQL\n"
        ),
        min_technical_requirements=1,
        profile="data_engineering",
    ),
    BenchmarkJD(
        jd_id="non-english-mixed",
        kind="non_english",
        title="Data Engineer (Nederlands/English)",
        company="AMS Data BV",
        text=(
            "Over de functie\n"
            "Je bouwt data pipelines met Python en Kafka.\n\n"
            "Requirements\n"
            "- 4 years of experience with Python and Airflow required\n"
            "- Ervaring met Snowflake en dbt is een vereiste\n\n"
            "Wij bieden\n"
            "- Een goed salaris, 401-equivalent pensioen en reiskosten\n"
        ),
        min_technical_requirements=1,
        forbidden_requirement_fragment="pensioen",
        profile="data_engineering",
    ),
)

#: The 8 technical JDs (all except the Workday multi-section and the
#: non-English-mixed row) must yield non-empty technical requirements.
TECHNICAL_JD_IDS = tuple(f.jd_id for f in FIXTURES if f.kind in {"clean", "traps", "adjacent"})


@dataclass(frozen=True)
class ProfileFixture:
    """The W2 my_profile.yaml content behind each ``profile`` name (03 §3.4).

    ``profile`` is the keyed profile template (industries ordered by weight,
    skills, tools, achievements); ``adjacent`` names the family it pivots to so
    the matcher goldens can assert the adjacency path (healthcare→pharma,
    finance→insurance).
    """

    profile_id: str
    profile: str
    adjacent: str = ""


PROFILES: dict[str, ProfileFixture] = {
    "data_engineering": ProfileFixture(
        profile_id="data_engineering",
        profile=(
            "version: 1\n"
            "identity:\n"
            "  name: Fixture Candidate\n"
            "  locations: [Dallas TX]\n"
            "industries:\n"
            "  - {name: finance, years: 5, systems: [data warehouses]}\n"
            "skills:\n"
            "  - {name: Python, level: expert, years: 7}\n"
            "  - {name: SQL, level: expert, years: 8}\n"
            "  - {name: Spark, level: advanced, years: 4}\n"
            "tools: [Snowflake, dbt, Airflow, Kafka, Terraform, Kubernetes, Docker, AWS, MLflow, Tableau, Looker, BigQuery]\n"
            "achievements:\n"
            "  - Cut claim-processing time 40% by rebuilding ingestion on Spark\n"
            "pivots: []\n"
        ),
    ),
    "analytics": ProfileFixture(
        profile_id="analytics",
        profile=(
            "version: 1\n"
            "identity:\n"
            "  name: Fixture Candidate\n"
            "  locations: [Dallas TX]\n"
            "industries:\n"
            "  - {name: finance, years: 4, systems: [analytics platforms]}\n"
            "skills:\n"
            "  - {name: SQL, level: expert, years: 6}\n"
            "  - {name: Python, level: advanced, years: 5}\n"
            "tools: [dbt, Snowflake, Looker, Tableau, BigQuery, Kafka]\n"
            "achievements:\n"
            "  - Rebuilt finance analytics models in dbt cutting refresh time 30%\n"
            "pivots: []\n"
        ),
    ),
    "pharma": ProfileFixture(
        profile_id="pharma",
        profile=(
            "version: 1\n"
            "identity:\n"
            "  name: Fixture Candidate\n"
            "  locations: [Boston MA]\n"
            "industries:\n"
            "  - {name: healthcare, years: 6, systems: [EHR, clinical workflows]}\n"
            "  - {name: pharma, years: 0, note: target pivot}\n"
            "skills:\n"
            "  - {name: SQL, level: expert, years: 8}\n"
            "  - {name: Python, level: advanced, years: 6}\n"
            "tools: [Snowflake, dbt, Airflow]\n"
            "achievements:\n"
            "  - Built HIPAA-compliant claims pipelines for population health reporting\n"
            "pivots:\n"
            "  - {from: healthcare, to: pharma, rationale: same data governance}\n"
        ),
        adjacent="healthcare→pharma",
    ),
    "finance": ProfileFixture(
        profile_id="finance",
        profile=(
            "version: 1\n"
            "identity:\n"
            "  name: Fixture Candidate\n"
            "  locations: [Chicago IL]\n"
            "industries:\n"
            "  - {name: finance, years: 5, systems: [trading data platforms]}\n"
            "skills:\n"
            "  - {name: SQL, level: expert, years: 7}\n"
            "  - {name: Python, level: advanced, years: 6}\n"
            "tools: [Snowflake, Tableau, Power BI, Kafka]\n"
            "achievements:\n"
            "  - Automated daily finance reconciliation across 12 warehouses\n"
            "pivots: []\n"
        ),
        adjacent="finance→insurance",
    ),
}
