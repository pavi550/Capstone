from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date


@dataclass
class Visit:
    visit_date: date
    description: str
    visit_id: int | None = None


@dataclass
class Pet:
    name: str
    birth_date: date
    pet_type: str
    pet_id: int | None = None
    visits: list[Visit] = field(default_factory=list)

    def add_visit(self, visit: Visit) -> None:
        self.visits.append(visit)


@dataclass
class Owner:
    first_name: str
    last_name: str
    address: str
    city: str
    telephone: str
    owner_id: int | None = None
    pets: list[Pet] = field(default_factory=list)

    def add_pet(self, pet: Pet) -> None:
        self.pets.append(pet)
