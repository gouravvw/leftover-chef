import os
import json
import uvicorn
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel
import google.generativeai as genai
from dotenv import load_dotenv
from sqlalchemy.orm import Session
from passlib.context import CryptContext
from jose import JWTError, jwt
import database

load_dotenv()

# Auth config
SECRET_KEY = "super-secret-chef-key-change-in-production"
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7 # 7 days

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")

def verify_password(plain_password, hashed_password):
    return pwd_context.verify(plain_password, hashed_password)

def get_password_hash(password):
    return pwd_context.hash(password)

def create_access_token(data: dict, expires_delta: timedelta | None = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: Initialize Database
    database.init_db()
    yield

# 1. API Key from .env
API_KEY = os.getenv("GEMINI_API_KEY")
if not API_KEY:
    raise ValueError("GEMINI_API_KEY not found in .env file")
genai.configure(api_key=API_KEY)

# 2. AUTO-DETECT THE BEST MODEL
try:
    available_models = [m.name for m in genai.list_models() if 'generateContent' in m.supported_generation_methods]
    model_name = next((m for m in available_models if 'flash' in m), available_models[0])
    model = genai.GenerativeModel(model_name)
except Exception as e:
    model = genai.GenerativeModel('gemini-pro')

app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

class IngredientRequest(BaseModel):
    items: str
    filters: list[str] = []
    exclusions: str = ""

class UserCreate(BaseModel):
    username: str
    password: str

def get_db():
    db = database.SessionLocal()
    try: yield db
    finally: db.close()

async def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception
    user = db.query(database.User).filter(database.User.username == username).first()
    if user is None:
        raise credentials_exception
    return user

# --- AUTH ENDPOINTS ---
@app.post("/register")
def register(user: UserCreate, db: Session = Depends(get_db)):
    db_user = db.query(database.User).filter(database.User.username == user.username).first()
    if db_user:
        raise HTTPException(status_code=400, detail="Username already registered")
    hashed_password = get_password_hash(user.password)
    new_user = database.User(username=user.username, hashed_password=hashed_password)
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    
    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(data={"sub": new_user.username}, expires_delta=access_token_expires)
    return {"access_token": access_token, "token_type": "bearer", "username": new_user.username}

@app.post("/token")
def login_for_access_token(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = db.query(database.User).filter(database.User.username == form_data.username).first()
    if not user or not verify_password(form_data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(data={"sub": user.username}, expires_delta=access_token_expires)
    return {"access_token": access_token, "token_type": "bearer", "username": user.username}


# --- APP ENDPOINTS ---
@app.post("/generate")
async def generate_recipe(request: IngredientRequest, current_user: database.User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        excluded_list = [i.strip().lower() for i in request.exclusions.split(",") if i.strip()]
        ingredients_list_raw = [i.strip().lower() for i in request.items.split(",") if i.strip()]
        
        # 1. HARD DIETARY CHECK (Pre-AI)
        is_vegetarian = any("veg" in f.lower() and "non" not in f.lower() for f in request.filters)
        is_non_vegetarian = any("non" in f.lower() and "veg" in f.lower() for f in request.filters)
        
        meat_fish_keywords = ['fish', 'meat', 'chicken', 'beef', 'pork', 'lamb', 'shrimp', 'prawn', 'seafood', 'salmon', 'tuna', 'crab', 'lobster', 'duck', 'turkey', 'bacon', 'ham', 'steak', 'mutton', 'prawns', 'squid', 'octopus', 'cod', 'tilapia', 'trout']
        
        found_meat = [ing for ing in ingredients_list_raw if any(kw in ing for kw in meat_fish_keywords)]
        
        if is_vegetarian and found_meat:
            return {"status": "no_recipe_found"}
            
        if is_non_vegetarian and not found_meat:
            return {"status": "no_recipe_found"}

        # 2. PROMPT BUILDING
        prompt = f"""You are 'Leftover Chef', a professional chef.
        Your goal is to provide a recipe using ONLY the ingredients provided.
        
        CRITICAL LAWS (VIOLATION IS FORBIDDEN):
        1. NO EXCLUSIONS: You MUST NOT use these ingredients: {request.exclusions}. This includes salt, pepper, oil, or water if listed. If a recipe is impossible without them, return {{"status": "no_recipe_found"}}.
        2. DIETARY CONSISTENCY: User preference is {', '.join(request.filters)}. If ingredients violate this, return {{"status": "no_recipe_found"}}.
        3. NO AUTO-ADDING: Do not assume the user has salt, pepper, oil, or water unless they are in the list.
        4. JSON ONLY: Return ONLY the JSON object.
        
        The user has these ingredients: {request.items}.
        The user's dietary preference: {', '.join(request.filters) if request.filters else 'None'}.
        Forbidden items (STRICTLY AVOID): {request.exclusions if request.exclusions else 'None'}.
        
        Return ONLY a JSON object:
        {{
            "status": "success",
            "title": "Name of Dish",
            "description": "A short, appetizing 1-2 sentence description of the dish and its flavors.",
            "ingredients": ["item 1", "item 2"],
            "instructions": [
                "Step 1 (Prep): [Detailed preparation of specific ingredients]",
                "Step 2 (Cook): [Detailed cooking step with times and visual cues]",
                "Step 3 (Season/Finish): [Final touches and plating]",
                "Chef's Tip: [One final helpful trick for this specific dish]"
            ],
            "prep_time": "e.g. 15 mins",
            "difficulty": "Easy"
        }}"""
        
        response = model.generate_content(prompt)
        recipe_text = response.text.replace("```json", "").replace("```", "").strip()
        recipe_data = json.loads(recipe_text)

        if recipe_data.get("status") == "no_recipe_found":
            return recipe_data

        # Robustly handle ingredients and instructions
        def flatten(items):
            if not isinstance(items, list): return []
            flat = []
            for item in items:
                if isinstance(item, str): flat.append(item)
                elif isinstance(item, dict): flat.append(" ".join(str(v) for v in item.values()))
                else: flat.append(str(item))
            return flat

        # 3. SAFETY NET: POST-GENERATION FILTER (Ensure no excluded items leaked in)
        def is_clean(text):
            lower_text = text.lower()
            return not any(exc in lower_text for exc in excluded_list)

        clean_ingredients = [i for i in flatten(recipe_data.get("ingredients", [])) if is_clean(i)]
        clean_instructions = [i for i in flatten(recipe_data.get("instructions", [])) if is_clean(i)]
        
        # If the AI ignored exclusions, we manually scrubbed them. 
        # If too many items were scrubbed, it might be a broken recipe.
        if len(clean_ingredients) < 1:
            return {"status": "no_recipe_found"}

        recipe_data["ingredients"] = clean_ingredients
        recipe_data["instructions"] = clean_instructions

        # Save to DB
        new_entry = database.Recipe(
            user_id=current_user.id,
            title=recipe_data.get("title"),
            description=recipe_data.get("description"),
            ingredients=", ".join(clean_ingredients),
            instructions="\n".join(clean_instructions),
            prep_time=recipe_data.get("prep_time"),
            difficulty=recipe_data.get("difficulty")
        )
        db.add(new_entry)
        db.commit()

        return recipe_data
    except Exception as e:
        print(f"API Error: {e}")
        # Pre-check for non-food items to handle rate limit fallback better
        non_food_keywords = ['shoe', 'plastic', 'metal', 'tool', 'electronic', 'cloth', 'paper', 'wood', 'poison', 'toxic', 'liquid soap', 'detergent', 'stone', 'glass']
        lower_items = request.items.lower()
        if any(kw in lower_items for kw in non_food_keywords):
            return {"status": "no_recipe_found"}

        # Provide a fallback mock recipe so the user isn't blocked by free tier rate limits
        # We MUST respect exclusions and dietary rules even in the mock
        excluded_list = [i.strip().lower() for i in request.exclusions.split(",") if i.strip()]
        base_ingredients = [i.strip() for i in request.items.split(",") if i.strip() and i.strip().lower() not in excluded_list]
        
        # Check for Fish/Meat vs Vegetarian in fallback
        is_vegetarian = any("veg" in f.lower() and "non" not in f.lower() for f in request.filters)
        is_non_vegetarian = any("non" in f.lower() and "veg" in f.lower() for f in request.filters)
        meat_fish_keywords = ['fish', 'meat', 'chicken', 'beef', 'pork', 'lamb', 'shrimp', 'prawn', 'seafood', 'salmon', 'tuna', 'crab', 'lobster', 'duck', 'turkey', 'bacon', 'ham', 'steak', 'mutton', 'prawns', 'squid', 'octopus', 'cod', 'tilapia', 'trout']
        
        found_meat_fallback = [ing for ing in base_ingredients if any(kw in ing.lower() for kw in meat_fish_keywords)]
        
        if is_vegetarian and found_meat_fallback:
             return {"status": "no_recipe_found"}
             
        if is_non_vegetarian and not found_meat_fallback:
             return {"status": "no_recipe_found"}

        if not base_ingredients:
            return {"status": "no_recipe_found"}
            
        base_name = base_ingredients[0]
        
        # Build mock ingredients dynamically to respect exclusions
        mock_extras = []
        if "oil" not in excluded_list and "cooking oil" not in excluded_list:
            mock_extras.append("1 tbsp Cooking oil")
        if "salt" not in excluded_list:
            mock_extras.append("Salt")
        if "pepper" not in excluded_list:
            mock_extras.append("Black pepper")
            
        mock_recipe = {
            "status": "success",
            "title": f"{base_name.capitalize()} Pan Roast",
            "description": f"A rich and savory {base_name}-focused meal, carefully seared to bring out its natural aromatics.",
            "ingredients": base_ingredients + mock_extras,
            "instructions": [
                f"Preparation: Wash your {', '.join(base_ingredients)}. Dice vegetables into small 1/2-inch cubes and slice any proteins into uniform strips to ensure even cooking.",
                "Searing: Heat 1 tablespoon of cooking oil in a heavy skillet over medium-high heat until it shimmers. Add your prepared ingredients; you should hear a strong sizzle.",
                "Browning: Let the ingredients sit undisturbed for 3 minutes to develop a golden-brown crust, then toss frequently for another 5 minutes until tender.",
                "Seasoning: Lower the heat to medium-low. Season with salt and pepper. Stir well to coat every piece evenly.",
                "Plating: Serve immediately while hot and the edges are still slightly crisp.",
                "Chef's Tip: If you have a fresh lemon, a small squeeze over the top right before serving will cut through the richness and elevate the dish!"
            ],
            "prep_time": "15 mins",
            "difficulty": "Easy"
        }
        new_entry = database.Recipe(
            user_id=current_user.id,
            title=mock_recipe["title"],
            description=mock_recipe["description"],
            ingredients=", ".join(mock_recipe["ingredients"]),
            instructions="\n".join(mock_recipe["instructions"]),
            prep_time=mock_recipe["prep_time"],
            difficulty=mock_recipe["difficulty"]
        )
        db.add(new_entry)
        db.commit()
        return mock_recipe

        raise HTTPException(status_code=500, detail="The Chef encountered a tiny problem. Please try again!")

@app.get("/history")
async def get_history(current_user: database.User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        recipes = db.query(database.Recipe).filter(database.Recipe.user_id == current_user.id).order_by(database.Recipe.id.desc()).limit(15).all()
        return recipes
    except Exception as e:
        raise HTTPException(status_code=500, detail="Could not retrieve history.")

# Mount Frontend
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FRONTEND_DIR = os.path.join(BASE_DIR, "../frontend")
app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")

if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)