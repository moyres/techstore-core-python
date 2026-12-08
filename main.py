import os
import io
import json
from datetime import datetime, timedelta, timezone
from typing import List, Optional

import jwt
import httpx
from fastapi import FastAPI, HTTPException, Depends, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, EmailStr
from pymongo import MongoClient
from bson import ObjectId
import bcrypt
from dotenv import load_dotenv
from google import genai
from google.genai import types
from fpdf import FPDF
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment

load_dotenv()

app = FastAPI(title="TechStore Core, Ventas & IA Microservice (FastAPI)")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Variables de entorno
MONGO_URI = os.getenv("MONGO_URI")
JWT_SECRET = os.getenv("JWT_SECRET", "TechStoreSuperSecretKey2026")
CATALOG_URL = os.getenv("CATALOG_SERVICE_URL", "https://techstore-catalog-node.onrender.com")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

# Conexión MongoDB Atlas
client_mongo = MongoClient(MONGO_URI)
db = client_mongo["techstore_nosql"]
col_roles = db["roles"]
col_usuarios = db["usuarios"]
col_ventas = db["ventas"]

def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")

def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))

# Cliente Google Gemini
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


# --- SEED INICIAL AUTOMÁTICO (Roles y Usuarios Base en MongoDB) ---
@app.on_event("startup")
def inicializar_datos_nosql():
    roles_base = [
        {"nombre": "Administrador", "permisos": ["all"]},
        {"nombre": "Vendedor", "permisos": ["ventas:crear", "ventas:leer", "productos:leer", "ia:consultar"]},
        {"nombre": "Consultor", "permisos": ["ventas:leer", "productos:leer", "reportes:leer"]},
    ]
    roles_ids = {}
    for r in roles_base:
        existente = col_roles.find_one({"nombre": r["nombre"]})
        if not existente:
            res = col_roles.insert_one(r)
            roles_ids[r["nombre"]] = res.inserted_id
        else:
            roles_ids[r["nombre"]] = existente["_id"]

    usuarios_base = [
        ("Admin TechStore", "admin@techstore.com", "Admin123", "Administrador"),
        ("Carlos Vendedor", "vendedor@techstore.com", "Vendedor123", "Vendedor"),
        ("Laura Consultora", "consultor@techstore.com", "Consultor123", "Consultor"),
    ]
    for nombre, email, password, rol_nom in usuarios_base:
        if not col_usuarios.find_one({"email": email}):
            col_usuarios.insert_one({
                "nombre_completo": nombre,
                "email": email,
                "password_hash": hash_password(password),
                "rol_id": roles_ids[rol_nom],
                "rol_nombre": rol_nom,
                "activo": True,
                "fecha_registro": datetime.now(timezone.utc)
            })


# --- MODELOS PYDANTIC ---
class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class UsuarioCreate(BaseModel):
    nombre_completo: str
    email: EmailStr
    password: str
    rol_nombre: str


class ItemVentaInput(BaseModel):
    id_producto: int
    cantidad: int


class VentaCreate(BaseModel):
    cliente_nombre: str = "Mostrador"
    metodo_pago: str = "Efectivo"
    items: List[ItemVentaInput]


class ChatIARequest(BaseModel):
    mensaje: str


# --- SEGURIDAD JWT ---
def obtener_usuario_actual(authorization: Optional[str] = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Token no proporcionado")
    token = authorization.split(" ")[1]
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expirado")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=403, detail="Token inválido")


# --- ENDPOINTS ---
@app.get("/")
def healthcheck():
    return {
        "servicio": "TechStore Core, Ventas & IA Microservice (Python/FastAPI)",
        "estado": "Activo",
        "base_datos": "MongoDB Atlas (NoSQL)",
        "catalogo_conectado": CATALOG_URL
    }


# 1. CU1: Iniciar Sesión / Autenticación
@app.post("/api/auth/login")
def login(datos: LoginRequest):
    usuario = col_usuarios.find_one({"email": datos.email, "activo": True})
    if not usuario:
        raise HTTPException(status_code=401, detail="Credenciales incorrectas")
    try:
        valido = verify_password(datos.password, usuario["password_hash"])
    except Exception:
        valido = False
    if not valido:
        raise HTTPException(status_code=401, detail="Credenciales incorrectas")

    expiracion = datetime.now(timezone.utc) + timedelta(hours=12)
    payload = {
        "sub": str(usuario["_id"]),
        "nombre": usuario["nombre_completo"],
        "email": usuario["email"],
        "rol": usuario["rol_nombre"],
        "exp": expiracion
    }
    token = jwt.encode(payload, JWT_SECRET, algorithm="HS256")
    return {
        "access_token": token,
        "token_type": "bearer",
        "usuario": {
            "id": str(usuario["_id"]),
            "nombre": usuario["nombre_completo"],
            "email": usuario["email"],
            "rol": usuario["rol_nombre"]
        }
    }


# 2. CU3: Gestionar Usuarios y Roles (NoSQL)
@app.get("/api/usuarios")
def listar_usuarios(user=Depends(obtener_usuario_actual)):
    if user["rol"] != "Administrador":
        raise HTTPException(status_code=403, detail="Solo el Administrador puede ver usuarios")
    lista = []
    for u in col_usuarios.find():
        lista.append({
            "id": str(u["_id"]),
            "nombre_completo": u["nombre_completo"],
            "email": u["email"],
            "rol_nombre": u["rol_nombre"],
            "activo": u["activo"]
        })
    return lista


@app.post("/api/usuarios", status_code=201)
def crear_usuario(nuevo: UsuarioCreate, user=Depends(obtener_usuario_actual)):
    if user["rol"] != "Administrador":
        raise HTTPException(status_code=403, detail="Solo el Administrador puede crear usuarios")
    if col_usuarios.find_one({"email": nuevo.email}):
        raise HTTPException(status_code=400, detail="El correo ya está registrado")
    rol_doc = col_roles.find_one({"nombre": nuevo.rol_nombre})
    if not rol_doc:
        raise HTTPException(status_code=400, detail="Rol inválido (use Administrador, Vendedor o Consultor)")

    res = col_usuarios.insert_one({
        "nombre_completo": nuevo.nombre_completo,
        "email": nuevo.email,
        "password_hash": hash_password(nuevo.password),
        "rol_id": roles_doc["_id"] if (roles_doc := rol_doc) else None,
        "rol_nombre": nuevo.rol_nombre,
        "activo": True,
        "fecha_registro": datetime.now(timezone.utc)
    })
    return {"id": str(res.inserted_id), "mensaje": "Usuario creado correctamente"}


@app.put("/api/usuarios/{usuario_id}/rol")
def cambiar_rol(usuario_id: str, rol_nombre: str, user=Depends(obtener_usuario_actual)):
    if user["rol"] != "Administrador":
        raise HTTPException(status_code=403, detail="Solo el Administrador puede asignar roles")
    rol_doc = col_roles.find_one({"nombre": rol_nombre})
    if not rol_doc:
        raise HTTPException(status_code=400, detail="Rol no válido")
    col_usuarios.update_one(
        {"_id": ObjectId(usuario_id)},
        {"$set": {"rol_id": rol_doc["_id"], "rol_nombre": rol_nombre}}
    )
    return {"mensaje": f"Rol actualizado a {rol_nombre}"}


# 3. CU4: Gestionar Ventas (Orquestación SOA FastAPI -> Node.js + MongoDB + GoQR API)
@app.post("/api/ventas", status_code=201)
async def registrar_venta(venta: VentaCreate, user=Depends(obtener_usuario_actual)):
    if user["rol"] not in ["Administrador", "Vendedor"]:
        raise HTTPException(status_code=403, detail="No tienes permisos para registrar ventas")

    total_docs = col_ventas.count_documents({}) + 1
    folio = f"VTA-2026-{total_docs:04d}"

    # Llamada REST interna al Microservicio Node.js para validar y descontar stock
    payload_stock = {
        "referencia_venta_id": folio,
        "items": [{"id_producto": i.id_producto, "cantidad": i.cantidad} for i in venta.items]
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(f"{CATALOG_URL}/api/productos/descontar-stock", json=payload_stock)

    if resp.status_code != 200:
        detalle_error = resp.json().get("error", "Error al descontar inventario")
        raise HTTPException(status_code=409, detail=detalle_error)

    datos_stock = resp.json()
    items_procesados = datos_stock["items_procesados"]
    tasa_usd = datos_stock["tasa_usd"]

    total_mxn = round(sum(i["subtotal_mxn"] for i in items_procesados), 2)
    total_usd = round(total_mxn * tasa_usd, 2)

    # URL dinámica de código QR usando la API externa pública GoQR
    texto_qr = f"TechStore|{folio}|Total:${total_mxn}MXN|Vendedor:{user['nombre']}"
    qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=180x180&data={texto_qr}"

    doc_venta = {
        "folio": folio,
        "vendedor": {
            "usuario_id": user["sub"],
            "nombre": user["nombre"]
        },
        "cliente_nombre": venta.cliente_nombre,
        "items": items_procesados,
        "total_mxn": total_mxn,
        "total_usd_referencia": total_usd,
        "tasa_cambio_aplicada": tasa_usd,
        "metodo_pago": venta.metodo_pago,
        "qr_comprobante_url": qr_url,
        "fecha_venta": datetime.now(timezone.utc)
    }

    res = col_ventas.insert_one(doc_venta)
    doc_venta["_id"] = str(res.inserted_id)
    doc_venta["fecha_venta"] = doc_venta["fecha_venta"].isoformat()
    return doc_venta


@app.get("/api/ventas")
def listar_ventas(user=Depends(obtener_usuario_actual)):
    filtro = {}
    if user["rol"] == "Vendedor":
        filtro = {"vendedor.usuario_id": user["sub"]}

    ventas = []
    for v in col_ventas.find(filtro).sort("fecha_venta", -1):
        v["_id"] = str(v["_id"])
        if isinstance(v.get("fecha_venta"), datetime):
            v["fecha_venta"] = v["fecha_venta"].isoformat()
        ventas.append(v)
    return ventas


# 4. Módulo de IA: Asistente Conversacional de Ventas y Stock (Google Gemini)
@app.post("/api/ia/asistente")
async def asistente_ventas_ia(req: ChatIARequest, user=Depends(obtener_usuario_actual)):
    if not gemini_client:
        raise HTTPException(status_code=500, detail="GEMINI_API_KEY no configurada en el servidor")

    # Obtener inventario vivo desde el microservicio de Node.js
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp_cat = await client.get(f"{CATALOG_URL}/api/productos/resumen-ia")

    inventario_vivo = resp_cat.json() if resp_cat.status_code == 200 else []

    system_prompt = f"""Eres "TechBot", el asistente experto en ventas e inventario de TechStore Electrónicos.
Asistes a un vendedor de la tienda en tiempo real.

REGLAS ESTRICTAS:
1. Basa TODAS tus respuestas únicamente en el INVENTARIO ACTUAL proporcionado abajo. Nunca inventes productos, precios ni existencias.
2. Si un producto tiene stock_actual == 0, indica que está agotado y sugiere inmediatamente una alternativa disponible de la misma categoría.
3. Aplica técnicas de venta cruzada (cross-selling): por cada producto principal consultado, sugiere 1 o 2 complementos disponibles en inventario (ej. laptops -> mouse/SSD/hub; smartphones -> audífonos).
4. Responde de forma concisa, amable y persuasiva, indicando siempre el SKU, precio en MXN y unidades disponibles.

INVENTARIO ACTUAL EN TIEMPO REAL:
{json.dumps(inventario_vivo, ensure_ascii=False)}"""

    try:
        response = gemini_client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=req.mensaje,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=0.3
            )
        )
        return {"respuesta": response.text}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error al consultar Gemini API: {str(e)}")


# 5. CU5: Reportes Profesionales en Excel (.xlsx) y PDF
@app.get("/api/reportes/excel")
def exportar_excel(user=Depends(obtener_usuario_actual)):
    if user["rol"] not in ["Administrador", "Consultor"]:
        raise HTTPException(status_code=403, detail="Solo Administrador y Consultor pueden descargar reportes")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Reporte de Ventas TechStore"

    # Encabezado corporativo
    ws["A1"] = "TECHSTORE ELECTRÓNICOS S.A. DE C.V."
    ws["A1"].font = Font(size=14, bold=True, color="1E3A8A")
    ws["A2"] = f"Reporte Ejecutivo de Ventas - Generado el {datetime.now().strftime('%d/%m/%Y %H:%M')}"
    ws["A2"].font = Font(italic=True, color="4B5563")

    headers = ["Folio", "Fecha", "Vendedor", "Cliente", "Método Pago", "Total MXN", "Total USD"]
    ws.append([])
    ws.append(headers)

    header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    for col_num in range(1, len(headers) + 1):
        cell = ws.cell(row=4, column=col_num)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center")

    total_general_mxn = 0
    for v in col_ventas.find().sort("fecha_venta", -1):
        fecha_str = v["fecha_venta"].strftime("%Y-%m-%d %H:%M") if isinstance(v["fecha_venta"], datetime) else str(v["fecha_venta"])[:16]
        ws.append([
            v["folio"],
            fecha_str,
            v["vendedor"]["nombre"],
            v["cliente_nombre"],
            v["metodo_pago"],
            v["total_mxn"],
            v["total_usd_referencia"]
        ])
        total_general_mxn += v["total_mxn"]

    ws.append([])
    ws.append(["", "", "", "", "TOTAL INGRESOS:", round(total_general_mxn, 2), ""])

    stream = io.BytesIO()
    wb.save(stream)
    stream.seek(0)

    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=Reporte_Ventas_TechStore.xlsx"}
    )


@app.get("/api/reportes/pdf")
def exportar_pdf(user=Depends(obtener_usuario_actual)):
    if user["rol"] not in ["Administrador", "Consultor"]:
        raise HTTPException(status_code=403, detail="Solo Administrador y Consultor pueden descargar reportes")

    pdf = FPDF()
    pdf.add_page()

    # Logotipo vectorial geométrico + Encabezado profesional
    pdf.set_fill_color(30, 58, 138)
    pdf.rect(10, 10, 190, 22, "F")
    pdf.set_fill_color(56, 189, 248)
    pdf.rect(14, 14, 14, 14, "F")
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", "B", 15)
    pdf.set_xy(32, 13)
    pdf.cell(0, 8, "TECHSTORE ELECTRONICOS - REPORTE DE VENTAS", ln=True)
    pdf.set_font("Helvetica", "", 9)
    pdf.set_xy(32, 21)
    pdf.cell(0, 6, f"Sistema de Gestion Multiplataforma SOA | Emitido: {datetime.now().strftime('%d/%m/%Y %H:%M')}", ln=True)

    pdf.ln(14)
    pdf.set_text_color(0, 0, 0)
    pdf.set_font("Helvetica", "B", 10)
    pdf.set_fill_color(226, 232, 240)

    col_widths = [32, 35, 45, 38, 40]
    titulos = ["Folio", "Fecha", "Vendedor", "Metodo", "Total (MXN)"]
    for i, t in enumerate(titulos):
        pdf.cell(col_widths[i], 8, t, border=1, fill=True, align="C")
    pdf.ln()

    pdf.set_font("Helvetica", "", 9)
    total_acumulado = 0.0
    for v in col_ventas.find().sort("fecha_venta", -1):
        fecha_str = v["fecha_venta"].strftime("%Y-%m-%d") if isinstance(v["fecha_venta"], datetime) else str(v["fecha_venta"])[:10]
        pdf.cell(col_widths[0], 8, v["folio"], border=1, align="C")
        pdf.cell(col_widths[1], 8, fecha_str, border=1, align="C")
        pdf.cell(col_widths[2], 8, v["vendedor"]["nombre"][:22], border=1)
        pdf.cell(col_widths[3], 8, v["metodo_pago"], border=1, align="C")
        pdf.cell(col_widths[4], 8, f"${v['total_mxn']:,.2f}", border=1, align="R")
        pdf.ln()
        total_acumulado += v["total_mxn"]

    pdf.ln(4)
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(150, 8, "TOTAL GENERAL DE VENTAS:", align="R")
    pdf.cell(40, 8, f"${total_acumulado:,.2f} MXN", border=1, align="R")

    pdf_bytes = bytes(pdf.output())
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=Reporte_Ventas_TechStore.pdf"}
    )