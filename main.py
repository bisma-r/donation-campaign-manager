import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Literal, Optional

from bson import ObjectId
from bson.errors import InvalidId
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from pymongo import ASCENDING, DESCENDING, MongoClient, ReturnDocument
from pymongo.errors import PyMongoError

load_dotenv()

# ---------------------------------------------------------------------------
# Configuration & Database Setup
# ---------------------------------------------------------------------------
MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
DB_NAME = os.getenv("DB_NAME", "donation_db")
ADMIN_PIN = os.getenv("ADMIN_PIN", "1234")

client: Optional[MongoClient] = None
db = None
campaigns_col = None
donations_col = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global client, db, campaigns_col, donations_col
    client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
    db = client[DB_NAME]
    campaigns_col = db["campaigns"]
    donations_col = db["donations"]

    # Create compound & sorting indexes for sub-second queries
    campaigns_col.create_index([("status", ASCENDING), ("category", ASCENDING)])
    campaigns_col.create_index([("created_at", DESCENDING)])
    donations_col.create_index([("campaign_id", ASCENDING), ("donated_at", DESCENDING)])
    donations_col.create_index([("donated_at", DESCENDING)])

    yield

    if client:
        client.close()


app = FastAPI(
    title="Donation Campaign Manager API",
    description="Real-time community fundraising & analytics backed by MongoDB",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Ensure static directory exists so server boots cleanly before index.html is added
os.makedirs("static", exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------
CategoryType = Literal["Education", "Healthcare", "Disaster Relief", "Community"]
CampaignStatusType = Literal["active", "completed", "closed"]
PaymentMethodType = Literal["Card", "Bank Transfer", "Easypaisa/JazzCash"]


class CampaignCreate(BaseModel):
    title: str = Field(..., min_length=3, max_length=120, examples=["Flood Relief Ration Drive"])
    description: str = Field(..., min_length=10, max_length=1500)
    category: CategoryType
    goal_amount: float = Field(..., gt=0, examples=[250000.0])
    deadline: str = Field(..., examples=["2026-12-31"])
    organizer_name: str = Field(..., min_length=2, max_length=80, examples=["Bahria Welfare Society"])


class CampaignStatusUpdate(BaseModel):
    status: CampaignStatusType


class DonationCreate(BaseModel):
    donor_name: Optional[str] = Field(default="Anonymous", max_length=80)
    is_anonymous: bool = Field(default=False)
    amount: float = Field(..., gt=0, examples=[2500.0])
    payment_method: PaymentMethodType = Field(default="Easypaisa/JazzCash")
    message: Optional[str] = Field(default="", max_length=300)


class PinVerifyRequest(BaseModel):
    pin: str


# ---------------------------------------------------------------------------
# Helpers & Security
# ---------------------------------------------------------------------------
def parse_object_id(id_str: str) -> ObjectId:
    try:
        return ObjectId(id_str)
    except (InvalidId, TypeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid ID format: '{id_str}'",
        )


def serialize_doc(doc: dict) -> dict:
    """Convert MongoDB document ObjectId and datetime fields into JSON-safe values."""
    if not doc:
        return doc
    result = dict(doc)
    if "_id" in result:
        result["id"] = str(result.pop("_id"))
    for key, val in result.items():
        if isinstance(val, datetime):
            result[key] = val.isoformat()
        elif isinstance(val, ObjectId):
            result[key] = str(val)
    return result


def verify_admin_pin(x_admin_pin: Optional[str] = Header(default=None)):
    if x_admin_pin != ADMIN_PIN:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-Admin-Pin header.",
        )


# ---------------------------------------------------------------------------
# Frontend & Health Routes
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
def serve_frontend():
    index_path = os.path.join("static", "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path)
    return JSONResponse(
        {
            "message": "Backend is running! Add static/index.html or test APIs at /docs.",
            "docs_url": "/docs",
        }
    )


@app.get("/api/health", tags=["System"])
def health_check():
    try:
        client.admin.command("ping")
        return {"status": "healthy", "database": DB_NAME}
    except PyMongoError as exc:
        raise HTTPException(status_code=503, detail=f"MongoDB unreachable: {str(exc)}")


@app.post("/api/admin/verify", tags=["Admin"])
def verify_pin_endpoint(payload: PinVerifyRequest):
    if payload.pin == ADMIN_PIN:
        return {"authorized": True}
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect Admin PIN")


# ---------------------------------------------------------------------------
# Campaign CRUD Endpoints
# ---------------------------------------------------------------------------
@app.get("/api/campaigns", tags=["Campaigns"])
def list_campaigns(
    category: Optional[str] = Query(default=None, description="Filter by category"),
    campaign_status: Optional[str] = Query(default=None, alias="status", description="Filter by status"),
    search: Optional[str] = Query(default=None, description="Search title or description"),
):
    query: dict = {}

    if category and category.lower() != "all":
        query["category"] = category

    if campaign_status and campaign_status.lower() != "all":
        query["status"] = campaign_status

    if search and search.strip():
        regex = {"$regex": search.strip(), "$options": "i"}
        query["$or"] = [{"title": regex}, {"description": regex}, {"organizer_name": regex}]

    cursor = campaigns_col.find(query).sort("created_at", DESCENDING)
    return [serialize_doc(doc) for doc in cursor]


@app.post("/api/campaigns", status_code=status.HTTP_201_CREATED, tags=["Campaigns"])
def create_campaign(
    payload: CampaignCreate,
    _: None = Depends(verify_admin_pin),
):
    now = datetime.now(timezone.utc)
    campaign_doc = {
        "title": payload.title.strip(),
        "description": payload.description.strip(),
        "category": payload.category,
        "goal_amount": round(float(payload.goal_amount), 2),
        "raised_amount": 0.0,
        "donor_count": 0,
        "deadline": payload.deadline,
        "organizer_name": payload.organizer_name.strip(),
        "status": "active",
        "created_at": now,
    }
    inserted = campaigns_col.insert_one(campaign_doc)
    campaign_doc["_id"] = inserted.inserted_id
    return serialize_doc(campaign_doc)


@app.patch("/api/campaigns/{campaign_id}/status", tags=["Campaigns"])
def update_campaign_status(
    campaign_id: str,
    payload: CampaignStatusUpdate,
    _: None = Depends(verify_admin_pin),
):
    oid = parse_object_id(campaign_id)
    updated = campaigns_col.find_one_and_update(
        {"_id": oid},
        {"$set": {"status": payload.status}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return serialize_doc(updated)


@app.delete("/api/campaigns/{campaign_id}", tags=["Campaigns"])
def delete_campaign(
    campaign_id: str,
    _: None = Depends(verify_admin_pin),
):
    oid = parse_object_id(campaign_id)
    deleted = campaigns_col.delete_one({"_id": oid})
    if deleted.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Campaign not found")

    # Clean up associated donation records for this campaign
    donations_result = donations_col.delete_many({"campaign_id": campaign_id})
    return {
        "deleted": True,
        "campaign_id": campaign_id,
        "deleted_donations": donations_result.deleted_count,
    }


# ---------------------------------------------------------------------------
# Atomic Donation Processing & Donor Feed Endpoints
# ---------------------------------------------------------------------------
@app.post("/api/campaigns/{campaign_id}/donate", status_code=status.HTTP_201_CREATED, tags=["Donations"])
def donate_to_campaign(campaign_id: str, payload: DonationCreate):
    oid = parse_object_id(campaign_id)
    campaign = campaigns_col.find_one({"_id": oid})

    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if campaign.get("status") == "closed":
        raise HTTPException(status_code=400, detail="This campaign is closed and no longer accepting donations.")

    clean_name = (payload.donor_name or "").strip()
    final_donor_name = "Anonymous" if (payload.is_anonymous or not clean_name) else clean_name
    donation_amount = round(float(payload.amount), 2)
    now = datetime.now(timezone.utc)

    # 1. Insert immutable transaction record into donations collection
    donation_doc = {
        "campaign_id": campaign_id,
        "campaign_title": campaign["title"],
        "donor_name": final_donor_name,
        "amount": donation_amount,
        "payment_method": payload.payment_method,
        "message": (payload.message or "").strip(),
        "donated_at": now,
    }
    inserted = donations_col.insert_one(donation_doc)
    donation_doc["_id"] = inserted.inserted_id

    # 2. Atomically increment raised_amount and donor_count via $inc
    updated_campaign = campaigns_col.find_one_and_update(
        {"_id": oid},
        {
            "$inc": {
                "raised_amount": donation_amount,
                "donor_count": 1,
            }
        },
        return_document=ReturnDocument.AFTER,
    )

    # 3. Auto-mark campaign as completed once goal is reached
    if (
        updated_campaign
        and updated_campaign["status"] == "active"
        and updated_campaign["raised_amount"] >= updated_campaign["goal_amount"]
    ):
        updated_campaign = campaigns_col.find_one_and_update(
            {"_id": oid},
            {"$set": {"status": "completed"}},
            return_document=ReturnDocument.AFTER,
        )

    return {
        "donation": serialize_doc(donation_doc),
        "campaign": serialize_doc(updated_campaign),
    }


@app.get("/api/campaigns/{campaign_id}/donations", tags=["Donations"])
def get_campaign_donations(
    campaign_id: str,
    limit: int = Query(default=25, ge=1, le=100),
):
    parse_object_id(campaign_id)
    cursor = (
        donations_col.find({"campaign_id": campaign_id})
        .sort("donated_at", DESCENDING)
        .limit(limit)
    )
    return [serialize_doc(doc) for doc in cursor]


# ---------------------------------------------------------------------------
# MongoDB Aggregation Analytics Endpoint
# ---------------------------------------------------------------------------
@app.get("/api/stats", tags=["Analytics"])
def get_analytics_stats():
    # Pipeline 1: Category-wise breakdown ($group + $sort)
    category_pipeline = [
        {
            "$group": {
                "_id": "$category",
                "total_raised": {"$sum": "$raised_amount"},
                "total_goal": {"$sum": "$goal_amount"},
                "campaign_count": {"$sum": 1},
                "donor_count": {"$sum": "$donor_count"},
            }
        },
        {"$sort": {"total_raised": -1}},
    ]
    by_category_raw = list(campaigns_col.aggregate(category_pipeline))
    by_category = [
        {
            "category": item["_id"],
            "total_raised": round(item["total_raised"], 2),
            "total_goal": round(item["total_goal"], 2),
            "campaign_count": item["campaign_count"],
            "donor_count": item["donor_count"],
        }
        for item in by_category_raw
    ]

    # Pipeline 2: Global KPIs across all campaigns
    global_pipeline = [
        {
            "$group": {
                "_id": None,
                "total_raised": {"$sum": "$raised_amount"},
                "total_goal": {"$sum": "$goal_amount"},
                "total_donors": {"$sum": "$donor_count"},
                "total_campaigns": {"$sum": 1},
                "active_campaigns": {
                    "$sum": {"$cond": [{"$eq": ["$status", "active"]}, 1, 0]}
                },
                "completed_campaigns": {
                    "$sum": {"$cond": [{"$eq": ["$status", "completed"]}, 1, 0]}
                },
            }
        }
    ]
    global_res = list(campaigns_col.aggregate(global_pipeline))
    summary = (
        {
            "total_raised": round(global_res[0]["total_raised"], 2),
            "total_goal": round(global_res[0]["total_goal"], 2),
            "total_donors": global_res[0]["total_donors"],
            "total_campaigns": global_res[0]["total_campaigns"],
            "active_campaigns": global_res[0]["active_campaigns"],
            "completed_campaigns": global_res[0]["completed_campaigns"],
            "top_category": by_category[0]["category"] if by_category else "N/A",
        }
        if global_res
        else {
            "total_raised": 0.0,
            "total_goal": 0.0,
            "total_donors": 0,
            "total_campaigns": 0,
            "active_campaigns": 0,
            "completed_campaigns": 0,
            "top_category": "N/A",
        }
    )

    # Pipeline 3: Top 5 funded campaigns
    top_campaigns_cursor = campaigns_col.find().sort("raised_amount", DESCENDING).limit(5)
    top_campaigns = [serialize_doc(doc) for doc in top_campaigns_cursor]

    # Pipeline 4: Recent 10 donations across the platform
    recent_donations_cursor = donations_col.find().sort("donated_at", DESCENDING).limit(10)
    recent_donations = [serialize_doc(doc) for doc in recent_donations_cursor]

    return {
        "summary": summary,
        "by_category": by_category,
        "top_campaigns": top_campaigns,
        "recent_donations": recent_donations,
    }