from sqlalchemy import create_engine, Column, Integer, String, Text, text, ForeignKey
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, relationship

# 1. Database Setup
DATABASE_URL = "sqlite:///./recipes.db"
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
# Optimize SQLite performance
with engine.connect() as conn:
    conn.execute(text("PRAGMA journal_mode=WAL;"))
    conn.execute(text("PRAGMA synchronous=NORMAL;"))

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

# 2. Table Definitions
class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True)
    hashed_password = Column(String)
    recipes = relationship("Recipe", back_populates="owner")

class Recipe(Base):
    __tablename__ = "recipes_v3" # upgraded for description storage
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    title = Column(String)
    description = Column(Text, nullable=True)
    ingredients = Column(String)
    instructions = Column(Text)
    prep_time = Column(String, nullable=True)
    difficulty = Column(String, nullable=True)
    
    owner = relationship("User", back_populates="recipes")

# 3. Initialization
def init_db():
    # Because we added a foreign key, dropping old structure by creating new tables
    Base.metadata.create_all(bind=engine)