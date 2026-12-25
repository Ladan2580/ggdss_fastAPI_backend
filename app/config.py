import json

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # MONGO_URI: str = "mongodb+srv://Greenvtu:Greenvtu123@my.uomd83r.mongodb.net/?appName=My"
    MONGO_URI: str="mongodb://Greenvtu:Greenvtu123@ac-ywytwgt-shard-00-00.uomd83r.mongodb.net:27017,ac-ywytwgt-shard-00-01.uomd83r.mongodb.net:27017,ac-ywytwgt-shard-00-02.uomd83r.mongodb.net:27017/?ssl=true&replicaSet=atlas-12v6jw-shard-0&authSource=admin"
    MONGO_DB: str = "gdss_tudun_wada"
    JWT_SECRET: str = "change-me"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 720
    CORS_ORIGINS: str = "http://localhost:5173,http://127.0.0.1:5173,https://arewatech.com,http://arewatech.com"
    SCHOOL_NAME: str = "Government Girls Day Secondary School Tudun Wada"
    SCHOOL_SHORT_NAME: str = "GGDSS Tudun Wada"
    SCHOOL_DISPLAY_NAME: str = "Government Girls Day Secondary School"
    SCHOOL_LOCATION: str = "Tudun Wada · Birnin Kebbi, Kebbi State"
    SCHOOL_ADDRESS: str = "No.2 Murtala Muhammed Road, Behind Central Mosque Birnin Kebbi"
    SCHOOL_LOCATION_LINE: str = "Tudun Wada, Birnin Kebbi, Kebbi State, Nigeria"
    SCHOOL_MOTTO: str = "The Key to Serenity and Ease"
    SCHOOL_MINISTRY: str = "MINISTRY FOR BASIC AND SECONDARY EDUCATION KEBBI STATE"
    SCHOOL_LOGO_FILENAME: str = "school_logo.jpeg"

    class Config:
        env_file = ".env"

    @property
    def cors_origins(self) -> list[str]:
        raw = self.CORS_ORIGINS.strip()
        if raw.startswith("["):
            try:
                values = json.loads(raw)
                configured = [str(o).strip() for o in values if str(o).strip()]
            except (json.JSONDecodeError, TypeError):
                configured = [o.strip() for o in raw.split(",") if o.strip()]
        else:
            configured = [o.strip() for o in raw.split(",") if o.strip()]
        for local_origin in ("http://localhost:5173", "http://127.0.0.1:5173"):
            if local_origin not in configured:
                configured.append(local_origin)
        return configured


settings = Settings()
