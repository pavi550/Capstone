from datetime import date

import pytest
from petclinic.models import Owner, Pet, Visit
from petclinic.service import PetClinicService


def test_register_owner_pet_and_visit():
    svc = PetClinicService()
    owner = svc.add_owner(
        Owner(
            first_name="George",
            last_name="Franklin",
            address="110 W. Liberty St.",
            city="Madison",
            telephone="6085551023",
        )
    )
    pet = svc.register_pet(owner, Pet(name="Leo", birth_date=date(2020, 9, 7), pet_type="cat"))
    visit = svc.schedule_visit(pet, Visit(visit_date=date(2026, 5, 1), description="Annual checkup"))

    assert owner.owner_id == 1
    assert pet.pet_id == 1
    assert visit.visit_id == 1
    assert len(owner.pets) == 1
    assert len(pet.visits) == 1


def test_register_pet_rejects_blank_name():
    svc = PetClinicService()
    owner = svc.add_owner(
        Owner("Betty", "Davis", "638 Cardinal Ave.", "Sun Prairie", "6085551749")
    )
    with pytest.raises(ValueError, match="Pet name"):
        svc.register_pet(owner, Pet(name="  ", birth_date=date(2021, 1, 1), pet_type="dog"))


def test_find_owners_pagination():
    svc = PetClinicService()
    for i in range(7):
        svc.add_owner(Owner(f"Owner{i}", "Davis", "Main St", "Madison", "6085550000"))

    page1 = svc.find_owners_by_last_name("Dav", page=1, page_size=5)
    page2 = svc.find_owners_by_last_name("Dav", page=2, page_size=5)
    assert page1["total_items"] == 7
    assert page1["total_pages"] == 2
    assert len(page1["items"]) == 5
    assert len(page2["items"]) == 2
