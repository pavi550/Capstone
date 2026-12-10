from __future__ import annotations

import math

from petclinic.models import Owner, Pet, Visit
from petclinic.validators import validate_pet, validate_visit


class PetClinicService:
    """In-memory PetClinic application service for rapid SDLC benchmarking."""

    def __init__(self) -> None:
        self._owners: list[Owner] = []
        self._next_owner_id = 1
        self._next_pet_id = 1
        self._next_visit_id = 1

    def add_owner(self, owner: Owner) -> Owner:
        owner.owner_id = self._next_owner_id
        self._next_owner_id += 1
        self._owners.append(owner)
        return owner

    def find_owners_by_last_name(
        self,
        last_name_prefix: str = "",
        *,
        page: int = 1,
        page_size: int = 5,
    ) -> dict[str, object]:
        prefix = last_name_prefix.strip().lower()
        matches = [o for o in self._owners if o.last_name.lower().startswith(prefix)]
        total_items = len(matches)
        total_pages = max(1, math.ceil(total_items / max(page_size, 1)))
        clamped_page = max(1, min(page, total_pages))
        start = (clamped_page - 1) * page_size
        end = start + page_size
        return {
            "items": matches[start:end],
            "current_page": clamped_page,
            "total_pages": total_pages,
            "total_items": total_items,
        }

    def register_pet(self, owner: Owner, pet: Pet) -> Pet:
        errors = validate_pet(pet)
        if errors:
            raise ValueError("; ".join(errors))
        pet.pet_id = self._next_pet_id
        self._next_pet_id += 1
        owner.add_pet(pet)
        return pet

    def schedule_visit(self, pet: Pet, visit: Visit) -> Visit:
        errors = validate_visit(visit)
        if errors:
            raise ValueError("; ".join(errors))
        visit.visit_id = self._next_visit_id
        self._next_visit_id += 1
        pet.add_visit(visit)
        return visit
