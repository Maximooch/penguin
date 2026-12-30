import json
import logging
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from starlette.websockets import WebSocketState

from penguin.system.session_paths import is_session_id, session_path

logger = logging.getLogger(__name__)


class WebInterface:
    def __init__(self, cli):
        self.app = FastAPI()
        self.cli = cli
        self.active_connections: dict[str, WebSocket] = {}

        # Setup CORS middleware
        self.app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

        # Initialize workspace paths
        self.workspace_path = Path("workspace")
        self.conversations_path = self.workspace_path / "conversations"
        self.conversations_path.mkdir(parents=True, exist_ok=True)

        # Setup routes
        self.setup_routes()

    def setup_routes(self):
        @self.app.get("/api/conversations")
        async def list_conversations():
            try:
                conversations = []
                for file in self.conversations_path.glob("*.json"):
                    if not is_session_id(file.stem) or file.is_symlink():
                        continue
                    try:
                        with open(file) as f:
                            data = json.load(f)
                            conversations.append(
                                {
                                    "metadata": {
                                        "session_id": file.stem,
                                        "title": data.get("title", "Untitled"),
                                        "last_active": data.get(
                                            "last_active", datetime.now().isoformat()
                                        ),
                                        "message_count": len(data.get("messages", [])),
                                    },
                                    "messages": data.get("messages", []),
                                }
                            )
                    except Exception as e:
                        print(f"Error reading conversation {file}: {e}")
                        continue

                # Sort by last_active descending
                conversations.sort(
                    key=lambda x: x["metadata"]["last_active"], reverse=True
                )
                return conversations

            except Exception as e:
                raise HTTPException(status_code=500, detail=str(e))

        @self.app.post("/api/conversations/new")
        async def create_conversation():
            try:
                # Generate new session ID
                session_id = datetime.now().strftime("%Y%m%d_%H%M%S")

                # Create new conversation file
                conversation_data = {
                    "title": "New Conversation",
                    "last_active": datetime.now().isoformat(),
                    "messages": [],
                }

                conversation_file = session_path(self.conversations_path, session_id)
                with open(conversation_file, "w") as f:
                    json.dump(conversation_data, f, indent=2)

                return {
                    "session_id": session_id,
                    "metadata": {
                        "title": conversation_data["title"],
                        "last_active": conversation_data["last_active"],
                        "message_count": 0,
                    },
                }

            except Exception as e:
                raise HTTPException(status_code=500, detail=str(e))

        @self.app.websocket("/ws/{session_id}")
        async def websocket_endpoint(websocket: WebSocket, session_id: str):
            await self.handle_websocket(websocket, session_id)

    async def handle_websocket(self, websocket: WebSocket, session_id: str):
        """Handle WebSocket connection for a chat session."""
        try:
            # Load existing messages from conversation file
            conversation_file = session_path(
                Path(self.cli.core.workspace_path) / "conversations", session_id
            )
            if conversation_file.is_file():
                with open(conversation_file) as f:
                    data = json.load(f)
                    # Add existing messages to conversation system
                    for msg in data.get("messages", []):
                        self.cli.core.conversation_system.add_message(
                            role=msg["role"], content=msg["content"]
                        )

            await websocket.accept()

            while True:
                try:
                    data = await websocket.receive_json()
                    user_message = data.get("text", "").strip()

                    if not user_message:
                        continue

                    # Add user message to conversation system
                    self.cli.core.conversation_system.add_message(
                        role="user", content=[{"text": user_message}]
                    )

                    # Get response from assistant
                    response = await self.cli.core.get_response(user_message)

                    # Add assistant response to conversation system
                    self.cli.core.conversation_system.add_message(
                        role="assistant", content=[{"text": response}]
                    )

                    # Send response back to client
                    await websocket.send_json({"response": response})

                except WebSocketDisconnect:
                    break
                except Exception as e:
                    logger.error(f"Error handling message: {e!s}")
                    await websocket.send_json(
                        {"error": f"Error processing message: {e!s}"}
                    )

        except Exception as e:
            logger.error(f"WebSocket error: {e!s}")
            if not websocket.client_state == WebSocketState.DISCONNECTED:
                await websocket.close()
