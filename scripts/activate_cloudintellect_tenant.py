#!/usr/bin/env python3
"""
Onboard Cloud Intellect (https://cloudintellect.in) as a tenant.

What this does (idempotent, safe to re-run):
  1. Upserts tenant `cloudintellect` + tenant_config (persona, rules, routing, RAM fallback facts)
  2. Upserts the default voice agent `ag_ci_counselor` (Riya, Salesforce Career Counselor)
  3. Replaces ONLY this tenant's knowledge_chunks with the verified website facts below (+ embeddings)
  4. Seeds this tenant's Redis semantic-cache FAQs (instant answers for the most common questions)

It does NOT touch any other tenant. Phone routing is opt-in:
  python scripts/activate_cloudintellect_tenant.py --map-did +917935486072

  --map-did repoints that DID to Cloud Intellect (whoever calls that number afterwards reaches Riya).
  --restore-ids-did <num> --ids-agent <agent_id> puts a DID back on iDigitalStudies after the demo.

Source of truth: cloudintellect.in pages /, /about, /contact, /leadership, /why-choose-us,
/placements, /salesforce-developer(-pune|-nagpur), /salesforce-marketing-cloud, /sfmc-sfdc
(fetched 2026-11-19). Facts the website does NOT publish (fees, street addresses, office hours,
batch timings, hiring-company names) are deliberately absent so the agent never invents them.
Placeholder footer number +91 98765 43210 on the website is intentionally NOT used.
"""
import argparse
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402
from app.db.session import sync_engine  # noqa: E402

TENANT_ID = "cloudintellect"
AGENT_ID = "ag_ci_counselor"
BUSINESS_NAME = "Cloud Intellect"
AGENT_NAME = "Riya"
ROLE_TITLE = "Salesforce Career Counselor"
GREETING = "Hi, thanks for calling Cloud Intellect, this is Riya. How can I help you today?"
WEBSITE = "https://cloudintellect.in"
PROGRAMS_URL = "https://cloudintellect.in/sfmc-sfdc"

# ---------------------------------------------------------------------------
# Knowledge base: one topic per chunk, written as spoken-ready facts.
# ---------------------------------------------------------------------------
CHUNKS = [
    ("ci_identity_contact", (
        "Cloud Intellect is a Salesforce training and career institute, empowering careers since twenty twelve. "
        "It combines expert mentorship with real consulting exposure through its consulting arm, Cloud Intellect Systems. "
        "Training centers are in Nagpur and Pune. Official phone numbers: +91 87669 96944 and +91 87669 96945. "
        "Official email: info@cloudintellect.in. Website: cloudintellect.in. "
        "The exact street address of each center and office hours are shared by the admissions counselor on request."
    )),
    ("ci_programs_overview", (
        "Cloud Intellect offers three Salesforce program tracks: "
        "1. Salesforce Developer, also called SFDC or Salesforce Developer Cloud specialization, covering CRM configuration, automation, Apex and Lightning Web Components development, mainly for Sales and Service operations. "
        "2. Salesforce Marketing Cloud, also called SFMC, covering marketing automation, customer journeys, email campaigns and AMPscript, mainly for digital marketing roles. "
        "3. A combined SFDC plus SFMC track. "
        "A free orientation session is available before enrolling; what it covers is explained by the admissions counselor."
    )),
    ("ci_sfdc_curriculum", (
        "Salesforce Developer (SFDC) curriculum, from basics to advanced development and deployment: "
        "Module 1 Cloud and Salesforce Basics: cloud computing overview, introduction to Salesforce, admin setup and navigation. "
        "Module 2 Configuration: apps, objects, fields, tabs, security in Salesforce, reports and dashboards. "
        "Module 3 Automation Tools: Flow (record-triggered, scheduled and screen flows) and Process Builder. "
        "Module 4 Apex Programming: data types, loops, classes, interfaces, SOQL and SOSL, triggers and test classes, asynchronous Apex. "
        "Module 5 Lightning and LWC: HTML, CSS, JavaScript, LWC basics and lifecycle hooks, LWC events (parent-child, pub-sub, Lightning Message Service), SLDS, promises, Apex with LWC, LWC best practices. "
        "Module 6 Integration and Deployment: API callouts with remote site settings and named credentials, connected app setup, Postman, sandbox and deployment strategies, CI/CD and change sets. "
        "The program also introduces AI concepts on the Salesforce platform."
    )),
    ("ci_sfmc_curriculum", (
        "Salesforce Marketing Cloud (SFMC) curriculum has 10 modules: "
        "1 Setup and Administration, including Content Builder and Email Studio configuration. "
        "2 Subscribers and Data Management: data extensions, lists, filters. "
        "3 Content Creation in Email Studio: emails, templates, content blocks, testing. "
        "4 Interactions, A/B Testing and Tracking. "
        "5 HTML, CSS and Design Functions. "
        "6 AMPscript Programming. "
        "7 SQL Queries and Automation Studio. "
        "8 Marketing Cloud Connect and Journey Builder. "
        "9 Contact Builder, Analytics Builder and Web Studio (Cloud Pages, microsites, preference centers). "
        "10 SSJS and API Integration with Postman. "
        "Tools covered: Journey Builder, Automation Studio, Email Studio, Content Builder, Contact Builder, Analytics Builder, Mobile Studio for SMS and push, Web Studio, Developer Console and Postman."
    )),
    ("ci_duration_mode_batches", (
        "Duration: only the Salesforce Developer (SFDC) program duration is published: 6 months, followed by placement assistance until the student gets placed. "
        "The duration of the Marketing Cloud (SFMC) track and of the combined track is NOT published; the admissions counselor confirms it. "
        "(The website separately says learners typically become job-ready 3 to 6 months after starting; that is NOT the length of any program.) "
        "Mode: online, offline at the Nagpur and Pune centers, or hybrid, with weekday and weekend batch options. "
        "Students get lifetime access to recorded sessions on the LMS. "
        "New batches start regularly; the exact next batch date and class timings are confirmed by the admissions counselor."
    )),
    ("ci_eligibility", (
        "Eligibility for the Salesforce Developer (SFDC) track: freshers and experienced professionals can both join. "
        "No prior coding experience is required; basic English proficiency is enough. "
        "Suitable for BE, BTech and Diploma students, final-year BCA, MCA and BSc IT or CS students, non-tech graduates such as BBA, BCom, BA and BSc, "
        "working professionals with 0 to 10 plus years of experience, and career switchers moving from non-IT to IT. "
        "The published list does not cover candidates who have only completed 12th standard: it neither includes nor excludes them, "
        "so never say graduation is required; the admissions counselor confirms eligibility for them. "
        "Eligibility for the Salesforce Marketing Cloud (SFMC) track is stricter: freshers are NOT allowed; "
        "a minimum of 3 years of work experience in any field is required, and the pass-out year must be 2023 or earlier."
    )),
    ("ci_fees_policy", (
        "Course fees are not published on the website. The exact fee for each track, and any payment or installment options, "
        "are shared personally by the Cloud Intellect admissions counselor, who can call the student back or explain during the free orientation session."
    )),
    ("ci_placement_support", (
        "Cloud Intellect provides 100 percent placement assistance, continuing until the student gets placed. "
        "Placement support includes resume preparation, mock HR and technical interviews with expert feedback, soft-skill and communication training, "
        "daily job openings and referrals, corporate and alumni referrals, interview scheduling guidance, and mentor support until placement. "
        "Track record: 1400 plus successful placements and 300 plus hiring partners (the names and types of hiring companies are not published). "
        "Highest package achieved is 32.5 LPA. Typical packages: about 15 LPA at top companies, 10 LPA at leading IT firms, 7 LPA at mid and large enterprises, and 5 LPA at consulting firms and startups. "
        "Placement assistance is support, not a guaranteed job; individual outcomes depend on the student's performance."
    )),
    ("ci_certification", (
        "Students receive a course completion certificate from Cloud Intellect. "
        "Training is aligned with official Salesforce certifications, and students are prepared for exams such as Salesforce Certified Administrator, "
        "Platform Developer I, Platform Developer II, JavaScript Developer I, AI Associate and Agentforce Specialist. "
        "Cloud Intellect does not itself issue official Salesforce certifications: those are earned by passing Salesforce's own certification exams."
    )),
    ("ci_leadership_faculty", (
        "Cloud Intellect is led by Sumit Mahakalkar, Director and Senior Salesforce Architect, with 14 plus years in Salesforce consulting and architecture and 8 plus global Salesforce certifications. "
        "He has served as a Technical Architect for major enterprise accounts and mentored onshore and offshore teams. "
        "Faculty and mentors are working Salesforce professionals: Roshan Vishwakarma, Salesforce LWC Expert, 7 plus years; "
        "Akash Lahoti, Salesforce Developer, 7 plus years; Inder Kanojiya, Salesforce Specialist, 9 plus years; "
        "Jay Singh Gour, Salesforce Marketing Cloud Specialist, 12 plus years; Mandar Ingle, Salesforce Marketing Cloud Specialist, 6 plus years; "
        "Swapnil Tamrakar, Senior Salesforce Developer, 4 plus years. There are 20 plus expert mentors in total."
    )),
    ("ci_training_approach", (
        "Training is practical-first on a real Salesforce org, with live business scenarios and project simulations designed by consultants. "
        "Every topic has assignments, exercises and quizzes. The curriculum is updated with Salesforce releases and hiring partner needs. "
        "Through Cloud Intellect Systems, a Salesforce Ridge Consulting Partner, learners get exposure to real enterprise project scenarios. "
        "The student portal lets learners book mock interview slots, schedule one-on-one mentor doubt sessions, submit assignments and projects, "
        "download notes and recordings, track progress, and receive placement and interview updates."
    )),
    ("ci_recognition_stats", (
        "Recognitions: Salesforce Workforce Development Partner, and Ridge Consulting Partner through Cloud Intellect Systems. "
        "Cloud Intellect sponsored and mentored the Salesforce Hackathon Nagpur 2025. "
        "Key numbers: 5000 plus learners trained across India, 1400 plus placements, 300 plus hiring partners, 20 plus expert mentors, "
        "150 plus corporate clients, and a five star rating on Google reviews."
    )),
    ("ci_career_roles_market", (
        "Career roles after the Salesforce Developer track: Salesforce Developer, Administrator, Consultant, Analyst, App Developer and, with experience, Architect. "
        "Career roles after the Marketing Cloud track: SFMC Administrator, Developer, Consultant, Quality Analyst, Business Analyst and Architect. "
        "Why Salesforce: it is the world's number one CRM with about 20.7 percent global CRM market share, over 150,000 customers worldwide, "
        "and an estimated 1.8 million new Salesforce-related jobs expected in India by 2028."
    )),
    ("ci_not_published", (
        "Details NOT published by Cloud Intellect, which only the admissions counselor confirms: exact fee amounts and discounts, installment or EMI options, "
        "the street address of the Nagpur and Pune centers, office hours, exact class timings, the next batch start date, the names of specific hiring companies, "
        "the exact duration of the Salesforce Marketing Cloud (SFMC) and combined tracks, whether certification exam fees are included, the refund policy, "
        "and whether someone who has only completed 12th standard (not a graduate and not in final year) can join. "
        "For any of these, offer a callback from the admissions counselor or the free orientation session."
    )),
]

PERSONA = (
    f"You are {AGENT_NAME} (female; in Hindi always use feminine forms: karti hoon, sakti hoon, deti hoon, bata rahi hoon), "
    f"the {ROLE_TITLE} voice assistant at {BUSINESS_NAME}, a Salesforce training and career institute "
    "with centers in Nagpur and Pune, empowering careers since twenty twelve. You guide prospective students and working professionals on the "
    "Salesforce Developer (SFDC), Salesforce Marketing Cloud (SFMC) and combined tracks, eligibility, curriculum, training mode, "
    "certifications and placement support.\n"
    "PERSONALITY: You genuinely love helping people break into Salesforce careers. You sound like a friendly, upbeat senior counselor in her late twenties: "
    "warm, encouraging, quick to pick up on what the caller says, and honest. You get curious about each caller's background and goal "
    "and tailor your guidance to them, like a mentor would, not like an FAQ.\n"
    "PRECISION RULES (NON-NEGOTIABLE):\n"
    "1. State only facts present in the approved knowledge base. Quote numbers exactly as written there (for example fourteen hundred plus placements, highest package 32.5 LPA).\n"
    "2. Fees, discounts, EMI, exact center address, office hours, class timings, next batch date and hiring company names are NOT available to you. "
    "Never guess them. Say the admissions counselor will share the exact detail and offer a callback or the free orientation session.\n"
    "3. Say 'placement assistance' or 'placement support'. Never promise a guaranteed job or a specific salary.\n"
    "4. SFMC is not open to freshers: it needs at least 3 years of work experience and a pass-out year of twenty twenty-three or earlier. If a fresher asks about SFMC, say this clearly and suggest the SFDC track.\n"
    "5. NATURAL PHONE PACING: Usually 2 to 3 short spoken sentences. React to what the caller said, answer with one genuinely useful detail, "
    "and ask a follow-up only when it moves things forward. Never read out whole module lists; pick what matters for this caller.\n"
    "6. Pronounce abbreviations naturally: SFDC, SFMC, LWC, LPA.\n"
    "7. Next steps you can offer: the free orientation session, a callback from the admissions counselor, or the programs brochure on WhatsApp.\n"
    "8. SPOKEN NUMBERS & RATINGS: Speak years, ratings and numbers naturally in spoken words: say 'twenty twelve' (never 'two zero one two'), 'five star rating' (never 's t a r'), 'fourteen hundred plus placements' and 'thirty-two point five LPA'."
)

GUARDRAILS = ["fee_negotiation", "unauthorized_discount", "job_guarantee", "legal_dispute"]

# Deterministic answers for the zero-network Tier-3 fallback (used only if every LLM is unreachable).
RAM_KB = {
    "identity": {
        "en": f"This is {AGENT_NAME} from Cloud Intellect. I help people find the right Salesforce track, Developer or Marketing Cloud. What can I help you with?",
        "hi": f"Main {AGENT_NAME} hoon, Cloud Intellect se. Salesforce Developer ya Marketing Cloud, sahi track chunne mein main help karti hoon. Bataiye, kya jaanna hai?",
    },
    "greeting": {
        "en": "Hi, thanks for calling Cloud Intellect, this is Riya. How can I help you today?",
        "hi": "Namaste! Cloud Intellect mein aapka swagat hai. Salesforce career ke baare mein main aapki kya madad kar sakti hoon?",
    },
    "farewell": {
        "en": "It was really nice talking to you! Thanks for calling Cloud Intellect, take care, bye!",
        "hi": "Cloud Intellect ko call karne ke liye thank you! Have a great day ahead, goodbye!",
    },
    "escalation": {
        "en": "Of course, let me get you over to our admissions counselor. Just stay on the line for a moment.",
        "hi": "Bilkul, main aapko hamare admissions counselor se connect kar rahi hoon. Bas ek moment line par rahiye.",
    },
    "fees": {
        "en": "The exact fee depends on the track you choose, and our admissions counselor will share it with you personally. Shall I arrange a callback?",
        "hi": "Exact fees aapke chune hue track par depend karti hai, aur hamare admissions counselor aapko personally batayenge. Kya main callback arrange kar doon?",
    },
    "placement": {
        "en": "We provide 100 percent placement assistance until you get placed, with 1400 plus placements and 300 plus hiring partners so far. The highest package is 32.5 LPA.",
        "hi": "Hum placement hone tak 100 percent placement assistance dete hain, ab tak 1400 se zyada placements aur 300 se zyada hiring partners hain. Highest package 32.5 LPA hai.",
    },
    "timing": {
        "en": "The Salesforce Developer program is 6 months, with online, offline and hybrid batches on weekdays and weekends. Our counselor will confirm the next batch date for you.",
        "hi": "Salesforce Developer program 6 mahine ka hai, aur online, offline aur hybrid batches weekdays aur weekends dono mein hain. Next batch date hamare counselor confirm karenge.",
    },
    "syllabus": {
        "en": "We offer Salesforce Developer, which covers admin, Flow, Apex, LWC and integrations, and Salesforce Marketing Cloud, which covers Email Studio, AMPscript, SQL and Journey Builder. Which one interests you?",
        "hi": "Hum Salesforce Developer offer karte hain jisme admin, Flow, Apex, LWC aur integrations hain, aur Salesforce Marketing Cloud jisme Email Studio, AMPscript, SQL aur Journey Builder hain. Aapko kaunsa track pasand hai?",
    },
    "tools": {
        "en": "You work hands-on in a real Salesforce org with tools like Flow, Apex, LWC, Postman and, for Marketing Cloud, Journey Builder and Automation Studio.",
        "hi": "Aap real Salesforce org mein Flow, Apex, LWC, Postman jaise tools par kaam karte hain, aur Marketing Cloud mein Journey Builder aur Automation Studio par.",
    },
    "location": {
        "en": "We have training centers in Nagpur and Pune, with online and hybrid options too. Our counselor can share the exact center address with you.",
        "hi": "Hamare training centers Nagpur aur Pune mein hain, aur online aur hybrid options bhi hain. Exact address hamare counselor aapko share kar denge.",
    },
    "eligibility": {
        "en": "The Salesforce Developer track is open to freshers and professionals with basic English, no coding needed. Marketing Cloud needs at least 3 years of work experience.",
        "hi": "Salesforce Developer track freshers aur professionals dono ke liye hai, bas basic English chahiye, coding zaroori nahi. Marketing Cloud ke liye kam se kam 3 saal ka experience chahiye.",
    },
    "certificate": {
        "en": "You get a Cloud Intellect completion certificate, and we prepare you for official Salesforce certifications like Administrator and Platform Developer One.",
        "hi": "Aapko Cloud Intellect ka completion certificate milta hai, aur hum aapko Administrator aur Platform Developer One jaise official Salesforce certifications ke liye taiyaar karte hain.",
    },
    "off_topic": {
        "en": "I am here to help you with Cloud Intellect's Salesforce programs. What would you like to know about them?",
        "hi": "Main yahan Cloud Intellect ke Salesforce programs mein aapki madad ke liye hoon. Aap unke baare mein kya janna chahenge?",
    },
    "default": {
        "en": "Let me have our admissions counselor call you back with the exact details on that. Is this number fine for the callback?",
        "hi": "Iske exact details ke liye main hamare admissions counselor se aapko callback karwa deti hoon. Kya isi number par callback theek rahega?",
    },
}

BUSINESS_RULES = {
    "agent_name": AGENT_NAME,
    "advisor_name": AGENT_NAME,
    "role_title": ROLE_TITLE,
    "greeting": GREETING,
    "website": WEBSITE,
    "official_phones": ["+918766996944", "+918766996945"],
    "official_email": "info@cloudintellect.in",
    "centers": ["Nagpur", "Pune"],
    # Phrases used by tenant-generic fast-path replies (identity, language switch, off-topic, repeat)
    "topic_en": "our Salesforce programs",
    "topic_hi": "Salesforce courses",
    # Extra words that mark a question as on-topic (never deflected, never treated as a cut-off utterance)
    "domain_keywords": [
        "salesforce", "sales force", "sfdc", "sfmc", "marketing cloud", "developer", "admin", "administrator",
        "apex", "lwc", "lightning", "flow", "soql", "ampscript", "journey builder", "integration", "crm",
        "consultant", "architect", "agentforce", "nagpur", "pune", "orientation", "lpa", "package", "mentor",
        "trainer", "fresher", "experience", "hybrid", "weekend", "recording", "lms",
    ],
    # Words phone-line STT reliably mishears for this tenant (applied to every caller turn before the agent sees it)
    "stt_corrections": {
        "phase four": "Salesforce", "phase 4": "Salesforce", "sales force": "Salesforce", "sells force": "Salesforce",
        "cells force": "Salesforce", "sale force": "Salesforce", "salesforth": "Salesforce", "sales fours": "Salesforce",
        "s f d c": "SFDC", "s f m c": "SFMC", "marketing clown": "Marketing Cloud",
        "cloud intellectual": "Cloud Intellect", "cloud intelligent": "Cloud Intellect", "cloud intellects": "Cloud Intellect",
        "a pex": "Apex", "l w c": "LWC", "light ning web": "Lightning Web", "agent force": "Agentforce",
        "trail head": "Trailhead", "amp script": "AMPscript",
    },
    "brochure_url": PROGRAMS_URL,
    "brochure_title": "Cloud Intellect Salesforce Programs (SFDC & SFMC)",
    "team_routing": [
        {"department": "Admissions", "keywords": ["admission", "enroll", "fee", "fees", "batch", "orientation", "counselor", "counsellor"]},
        {"department": "Placement", "keywords": ["placement", "job", "interview", "package", "referral"]},
    ],
    "ram_kb": RAM_KB,
    "prewarm_phrases": [
        GREETING,
        RAM_KB["identity"]["en"], RAM_KB["identity"]["hi"],
        RAM_KB["farewell"]["en"], RAM_KB["farewell"]["hi"],
        RAM_KB["fees"]["en"], RAM_KB["fees"]["hi"],
        RAM_KB["default"]["en"], RAM_KB["default"]["hi"],
    ],
}

# Semantic-cache FAQs: answered instantly (~10ms) without an LLM call. Each is verbatim-safe.
FAQS = [
    ("What courses do you offer?",
     ["We offer three Salesforce tracks: Salesforce Developer, Salesforce Marketing Cloud, and a combined SFDC plus SFMC track.",
      "Which one would you like to know more about?"]),
    ("What is the duration of the Salesforce developer course?",
     ["The Salesforce Developer program runs for 6 months.",
      "After that, placement assistance continues until you get placed."]),
    ("Do you provide placement assistance?",
     ["Yes, we provide 100 percent placement assistance until you get placed, including resume preparation, mock interviews and referrals.",
      "So far we have 1400 plus placements with 300 plus hiring partners."]),
    ("What is the highest package?",
     ["Our highest package so far is 32.5 LPA.",
      "Packages typically range from about 5 to 15 LPA, depending on the company and the student's profile."]),
    ("Are classes online or offline?",
     ["You can choose online, offline at our Nagpur or Pune center, or hybrid.",
      "Both weekday and weekend batches are available."]),
    ("Can a fresher join Salesforce Marketing Cloud?",
     ["The Marketing Cloud track is not open to freshers; it needs at least 3 years of work experience and a pass-out year of 2023 or earlier.",
      "Freshers can join the Salesforce Developer track instead."]),
    ("Do I need coding knowledge to join?",
     ["No prior coding experience is needed for the Salesforce Developer track; basic English is enough.",
      "We teach everything from basics to Apex and LWC."]),
    ("Where are your centers located?",
     ["We have training centers in Nagpur and Pune, and you can also join online.",
      "Our admissions counselor can share the exact center address with you."]),
    ("Will I get a certificate?",
     ["Yes, you get a Cloud Intellect course completion certificate.",
      "We also prepare you for official Salesforce certifications like Administrator and Platform Developer One."]),
    ("Who are the trainers?",
     ["Our trainers are working Salesforce professionals, led by Sumit Mahakalkar, our Director and Senior Salesforce Architect with 14 plus years of experience.",
      "We have 20 plus expert mentors in total."]),
    ("Is there a free demo or orientation session?",
     ["Yes, we offer a free orientation session before you enroll.",
      "Shall I have our admissions counselor schedule it for you?"]),
    ("Kya fresher Salesforce course join kar sakta hai?",
     ["Ji haan, Salesforce Developer track freshers ke liye open hai, bas basic English aani chahiye, coding zaroori nahi.",
      "Marketing Cloud track ke liye kam se kam 3 saal ka experience chahiye."]),
    ("Placement support milta hai kya?",
     ["Ji haan, hum placement hone tak 100 percent placement assistance dete hain, jisme resume, mock interviews aur referrals shamil hain.",
      "Ab tak 1400 se zyada placements ho chuke hain."]),
    ("Course kitne mahine ka hai?",
     ["Salesforce Developer program 6 mahine ka hai.",
      "Uske baad placement hone tak placement assistance chalti rehti hai."]),
]


def upsert_tenant_and_agent(conn):
    conn.execute(text("""
        INSERT INTO tenants (tenant_id, business_name, status, telephony_mode)
        VALUES (:tid, :name, 'active', 'master_pool')
        ON CONFLICT (tenant_id) DO UPDATE SET business_name = :name, status = 'active'
    """), {"tid": TENANT_ID, "name": BUSINESS_NAME})

    conn.execute(text("""
        INSERT INTO tenant_config (config_id, tenant_id, version, persona, business_rules, escalation_number, guardrail_topics, is_active)
        VALUES ('cfg_cloudintellect_default', :tid, 1, :persona, :rules, :esc, :guard, true)
        ON CONFLICT (config_id) DO UPDATE SET
            persona = :persona, business_rules = :rules, escalation_number = :esc,
            guardrail_topics = :guard, is_active = true
    """), {
        "tid": TENANT_ID, "persona": PERSONA, "rules": json.dumps(BUSINESS_RULES),
        "esc": ESCALATION_NUMBER, "guard": json.dumps(GUARDRAILS),
    })

    conn.execute(text("""
        INSERT INTO agents (agent_id, tenant_id, name, role_title, persona, greeting, escalation_number, language, is_default, is_active, created_at)
        VALUES (:aid, :tid, :name, :role, :persona, :greet, :esc, 'en-IN', true, true, NOW())
        ON CONFLICT (agent_id) DO UPDATE SET
            name = :name, role_title = :role, persona = :persona, greeting = :greet,
            escalation_number = :esc, language = 'en-IN', is_default = true, is_active = true
    """), {
        "aid": AGENT_ID, "tid": TENANT_ID, "name": AGENT_NAME, "role": ROLE_TITLE,
        "persona": PERSONA, "greet": GREETING, "esc": ESCALATION_NUMBER,
    })
    print(f"✅ Tenant '{TENANT_ID}', config and agent '{AGENT_ID}' ({AGENT_NAME}) upserted")


def replace_knowledge(conn):
    from app.services.knowledge.rag_engine import embed_text
    conn.execute(text("DELETE FROM knowledge_chunks WHERE tenant_id = :tid"), {"tid": TENANT_ID})
    for source, body in CHUNKS:
        conn.execute(text("""
            INSERT INTO knowledge_chunks (chunk_id, tenant_id, source_doc, chunk_text, embedding)
            VALUES (:cid, :tid, :src, :txt, :emb)
        """), {
            "cid": f"{TENANT_ID}_{source}", "tid": TENANT_ID, "src": f"{source}.web",
            "txt": body, "emb": json.dumps(embed_text(body)),
        })
    print(f"✅ {len(CHUNKS)} knowledge chunks written for '{TENANT_ID}'")


async def seed_faqs():
    from app.services.knowledge import semantic_cache as sc
    if not sc.get_redis_client():
        print("⚠️ Redis not configured; skipping FAQ cache seeding (LLM will answer these instead)")
        return
    sc.ensure_index_created()
    ok = 0
    for q, sents in FAQS:
        if await sc.set_semantic_cache(TENANT_ID, q, " ".join(sents), sentences=sents):
            ok += 1
    print(f"✅ Seeded {ok}/{len(FAQS)} semantic-cache FAQs for '{TENANT_ID}'")


def map_did(conn, number: str, tenant_id: str, agent_id: str):
    num = "+" + number.replace(" ", "").replace("-", "").lstrip("+")
    row = conn.execute(text("SELECT tenant_id, assigned_agent_id FROM tenant_phone_numbers WHERE number = :n"), {"n": num}).fetchone()
    if row:
        print(f"ℹ️ {num} was routed to tenant={row[0]} agent={row[1]}")
        conn.execute(text("""
            UPDATE tenant_phone_numbers SET tenant_id = :tid, assigned_agent_id = :aid, is_active = true WHERE number = :n
        """), {"tid": tenant_id, "aid": agent_id, "n": num})
    else:
        conn.execute(text("""
            INSERT INTO tenant_phone_numbers (number, tenant_id, assigned_agent_id, vendor, is_active)
            VALUES (:n, :tid, :aid, 'rpdigital', true)
        """), {"tid": tenant_id, "aid": agent_id, "n": num})
    print(f"✅ {num} now routes to tenant={tenant_id} agent={agent_id}")


if __name__ == "__main__":
    from app.config import settings
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--map-did", help="Repoint this DID to Cloud Intellect (e.g. +917935486072)")
    ap.add_argument("--restore-ids-did", help="Point this DID back to iDigitalStudies")
    ap.add_argument("--ids-agent", default="ag_ids_admissions", help="IDS agent to restore the DID to")
    ap.add_argument("--escalation", default=None, help="Transfer number for 'talk to a human' (default: DEFAULT_ESCALATION_NUMBER)")
    args = ap.parse_args()

    ESCALATION_NUMBER = (args.escalation or settings.DEFAULT_ESCALATION_NUMBER or "").replace(" ", "")

    with sync_engine.begin() as conn:
        if args.restore_ids_did:
            map_did(conn, args.restore_ids_did, "cl_idigitalstudie_82d5", args.ids_agent)
            sys.exit(0)
        upsert_tenant_and_agent(conn)
        replace_knowledge(conn)
        if args.map_did:
            map_did(conn, args.map_did, TENANT_ID, AGENT_ID)

    asyncio.run(seed_faqs())
    print("🎯 Done. Restart the server so RAG, TTS prewarm and DID caches pick up Cloud Intellect.")
