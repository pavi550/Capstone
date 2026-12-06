from __future__ import annotations

from petclinic.models import Pet, Visit


def validate_pet(pet: Pet) -> list[str]:
    """Return a list of validation error messages for a Pet."""
    errors: list[str] = []
    if not pet.name or not pet.name.strip():
        errors.append("Pet name is required.")
    if pet.birth_date is None:
        errors.append("Pet birth_date is required.")
    if not pet.pet_type or not pet.pet_type.strip():
        errors.append("Pet type is required.")
    return errors


def validate_visit(visit: Visit) -> list[str]:
    """Return a list of validation error messages for a Visit."""
    errors: list[str] = []
    if visit.visit_date is None:
        errors.append("Visit date is required.")
    if not visit.description or not visit.description.strip():
        errors.append("Visit description is required.")
    return errors
