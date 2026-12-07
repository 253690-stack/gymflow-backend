from fastapi import FastAPI, HTTPException, Header, Depends
from pydantic import BaseModel
from typing import List, Optional
import uuid
from datetime import datetime
import os
import json
import firebase_admin
from firebase_admin import credentials, messaging

app = FastAPI(title="GymFlow API", version="1.0.0")

firebase_creds_raw = os.getenv("FIREBASE_CREDENTIALS_JSON")
if firebase_creds_raw and not firebase_admin._apps:
    cred_dict = json.loads(firebase_creds_raw)
    cred = credentials.Certificate(cred_dict)
    firebase_admin.initialize_app(cred)

# --- MODELOS ---
class AuthRequest(BaseModel):
    correo: str
    contrasena: str
    nombre: Optional[str] = None
    rol: Optional[str] = "ATLETA"

class AtletaResumen(BaseModel):
    nombre: str
    correo: str

class AuthResponse(BaseModel):
    token: str
    usuarioId: str
    nombre: Optional[str] = None
    rol: str = "ATLETA"

class Rutina(BaseModel):
    id: Optional[str] = None
    nombre: str
    grupoMuscular: str
    series: int
    repeticiones: int
    activa: bool
    fechaCreacion: Optional[str] = None
    atletaCorreo: Optional[str] = None  # Opcional: usado cuando un Coach asigna a un Atleta

class ContactRequest(BaseModel):
    nombre: str
    correo: str
    mensaje: str

class DeviceTokenRequest(BaseModel):
    fcmToken: str

    

# --- BASE DE DATOS EN MEMORIA ---
users_db = {}       # correo -> {id, correo, pass, nombre, rol}
rutinas_db = {}     # rutina_id -> dict con datos de Rutina + owner_id
devices_db: dict[str, str] = {}    # correo -> fcmToken
contacts_db = []    # mensajes de Contáctame

# --- DEPENDENCIA DE SEGURIDAD (Valida Token y devuelve usuario actual) ---
def get_current_user(authorization: Optional[str] = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Token no proporcionado")
    
    token = authorization.replace("Bearer ", "").strip()
    if not token.startswith("fake-jwt-"):
        raise HTTPException(status_code=401, detail="Token inválido")
    
    user_id = token.replace("fake-jwt-", "")
    for user in users_db.values():
        if user["id"] == user_id:
            return user
            
    raise HTTPException(status_code=401, detail="Sesión expirada o usuario no encontrado")

# --- ENDPOINTS DE AUTENTICACIÓN Y PERFIL ---
@app.post("/register", response_model=AuthResponse)
def register(req: AuthRequest):
    correo = req.correo.strip().lower()
    if correo in users_db:
        raise HTTPException(status_code=400, detail="El usuario ya existe")
    
    user_id = str(uuid.uuid4())
    rol_valido = (req.rol or "ATLETA").strip().upper()
    if rol_valido not in ("ATLETA", "COACH"):
        rol_valido = "ATLETA"

    nombre_usuario = (req.nombre or correo.split("@")[0]).strip()
    users_db[correo] = {
        "id": user_id,
        "correo": correo,
        "pass": req.contrasena,
        "nombre": nombre_usuario,
        "rol": rol_valido
    }
    
    return AuthResponse(
        token=f"fake-jwt-{user_id}",
        usuarioId=user_id,
        nombre=nombre_usuario,
        rol=rol_valido
    )

@app.post("/login", response_model=AuthResponse)
def login(req: AuthRequest):
    correo = req.correo.strip().lower()
    user = users_db.get(correo)
    if not user or user["pass"] != req.contrasena:
        raise HTTPException(status_code=401, detail="Credenciales incorrectas")
    
    return AuthResponse(
        token=f"fake-jwt-{user['id']}",
        usuarioId=user["id"],
        nombre=user["nombre"],
        rol=user["rol"]
    )

@app.get("/users/me")
def get_me(current_user: dict = Depends(get_current_user)):
    return {
        "usuarioId": current_user["id"],
        "correo": current_user["correo"],
        "nombre": current_user["nombre"],
        "rol": current_user["rol"]
    }

# --- ENDPOINTS CRUD DE RUTINAS (Aisladas por usuario y rol) ---
@app.get("/rutinas", response_model=List[Rutina])
def get_rutinas(current_user: dict = Depends(get_current_user)):
    correo_actual = current_user["correo"].strip().lower()
    resultado = [
        Rutina(**r)
        for r in rutinas_db.values()
        if r.get("owner_id") == current_user["id"]
        or (r.get("atletaCorreo") and r["atletaCorreo"].strip().lower() == correo_actual)
    ]
    return resultado

@app.post("/rutinas", response_model=Rutina)
def create_rutina(rutina: Rutina, current_user: dict = Depends(get_current_user)):
    rutina_id = str(uuid.uuid4())
    fecha = rutina.fechaCreacion or datetime.now().strftime("%Y-%m-%d")
    atleta_destino = rutina.atletaCorreo.strip().lower() if rutina.atletaCorreo else None

    # Solo un COACH puede asignar rutinas a otro correo de atleta
    if atleta_destino and current_user["rol"] != "COACH":
        raise HTTPException(status_code=403, detail="Solo un Coach puede asignar rutinas a atletas")
    if atleta_destino:
        print(f"[FCM] Buscando token para: {atleta_destino} | Apps init: {bool(firebase_admin._apps)}")
        token_fcm = devices_db.get(atleta_destino)
        if not token_fcm:
            print(f"[FCM] No hay token registrado para {atleta_destino}. Tokens actuales: {list(devices_db.keys())}")
        elif firebase_admin._apps:
            try:
                mensaje = messaging.Message(
                    notification=messaging.Notification(
                        title="¡Nuevo plan de entrenamiento!",
                        body=f"Tu coach te asignó: {rutina.nombre}"
                    ),
                    data={"rutinaId": rutina_id},
                    token=token_fcm
                )
                msg_id = messaging.send(mensaje)
                print(f"[FCM] Enviado correctamente: {msg_id}")
            except Exception as e:
                print(f"[FCM] Error de Firebase: {e}")

    registro = {
        "id": rutina_id,
        "nombre": rutina.nombre,
        "grupoMuscular": rutina.grupoMuscular,
        "series": rutina.series,
        "repeticiones": rutina.repeticiones,
        "activa": rutina.activa,
        "fechaCreacion": fecha,
        "atletaCorreo": atleta_destino,
        "owner_id": current_user["id"]
    }
    rutinas_db[rutina_id] = registro

    # Enviar notificación push FCM si el Coach asignó la rutina a un atleta registrado
    if atleta_destino and firebase_admin._apps:
        token_fcm = devices_db.get(atleta_destino)
        if token_fcm:
            try:
                mensaje = messaging.Message(
                    notification=messaging.Notification(
                        title="¡Nuevo plan de entrenamiento!",
                        body=f"Tu coach te asignó: {rutina.nombre}"
                    ),
                    data={"rutinaId": rutina_id},
                    token=token_fcm
                )
                messaging.send(mensaje)
            except Exception as e:
                print(f"Error enviando push FCM: {e}")

    return Rutina(**registro)
@app.put("/rutinas/{id}", response_model=Rutina)
def update_rutina(id: str, rutina: Rutina, current_user: dict = Depends(get_current_user)):
    existente = rutinas_db.get(id)
    if not existente:
        raise HTTPException(status_code=404, detail="Rutina no encontrada")
    
    es_dueno = existente["owner_id"] == current_user["id"]
    es_atleta_asignado = (
        existente.get("atletaCorreo") == current_user["correo"]
    )
    if not (es_dueno or es_atleta_asignado):
        raise HTTPException(status_code=403, detail="No tienes permiso para modificar esta rutina")

    existente.update({
        "nombre": rutina.nombre,
        "grupoMuscular": rutina.grupoMuscular,
        "series": rutina.series,
        "repeticiones": rutina.repeticiones,
        "activa": rutina.activa,
        "fechaCreacion": rutina.fechaCreacion or existente["fechaCreacion"],
        "atletaCorreo": rutina.atletaCorreo.strip().lower() if rutina.atletaCorreo else existente.get("atletaCorreo")
    })
    return Rutina(**existente)

@app.delete("/rutinas/{id}")
def delete_rutina(id: str, current_user: dict = Depends(get_current_user)):
    existente = rutinas_db.get(id)
    if not existente:
        raise HTTPException(status_code=404, detail="Rutina no encontrada")
    if existente["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=403, detail="Solo el creador puede eliminar esta rutina")
    
    del rutinas_db[id]
    return {"status": "ok"}



@app.get("/atletas", response_model=List[AtletaResumen])
def get_atletas(current_user: dict = Depends(get_current_user)):
    if current_user["rol"] != "COACH":
        raise HTTPException(status_code=403, detail="Solo los Coaches pueden consultar atletas")
    
    return [
        AtletaResumen(nombre=u["nombre"], correo=u["correo"])
        for u in users_db.values()
        if u.get("rol") == "ATLETA"
    ]

# --- ENDPOINTS DE SOPORTE Y DISPOSITIVOS FCM ---
@app.post("/contact")
def send_contact(req: ContactRequest, current_user: dict = Depends(get_current_user)):
    contacts_db.append({
        "user_id": current_user["id"],
        "nombre": req.nombre,
        "correo": req.correo,
        "mensaje": req.mensaje,
        "fecha": datetime.now().isoformat()
    })
    return {"status": "ok", "detail": "Mensaje recibido correctamente"}

@app.post("/devices")
def register_device(data: DeviceTokenRequest, current_user: dict = Depends(get_current_user)):
    correo = current_user["correo"].strip().lower()
    devices_db[correo] = data.fcmToken.strip()
    return {"status": "ok", "correo": correo}

@app.delete("/devices")
def unregister_device(current_user: dict = Depends(get_current_user)):
    correo = current_user["correo"].strip().lower()
    devices_db.pop(correo, None)
    return {"status": "deleted"}