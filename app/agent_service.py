"""Agent-related business logic."""

from sqlalchemy.orm import Session

from .models import Agent
from .schemas import AgentOut


def get_agents(db: Session) -> list[AgentOut]:
    agents = db.query(Agent).filter(Agent.enabled == True)  # noqa: E712 — expresión SQLAlchemy.all()
    return [AgentOut.model_validate(a) for a in agents]


def get_agent_by_id(db: Session, agent_id: int) -> Agent | None:
    return db.query(Agent).filter(Agent.id == agent_id).first()
