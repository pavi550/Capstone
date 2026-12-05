import re
import time

_TEST_ANNOTATIONS = {"Test", "ParameterizedTest", "RepeatedTest", "TestFactory", "TestTemplate"}
_LIFECYCLE_ANNOTATIONS = {"BeforeEach", "BeforeAll", "AfterEach", "AfterAll"}
_INTEGRATION_ANNOTATIONS = {"SpringBootTest", "Testcontainers", "SpringJUnitConfig"}
_SLICE_ANNOTATIONS = {"WebMvcTest", "DataJpaTest", "JsonTest", "RestClientTest"}
_MOCK_MARKERS = ("org.mockito", "MockitoBean", "MockBean", "MockMvc", "Mock")
_TEST_SUFFIXES = ("IntegrationTests", "IntegrationTest", "Tests", "Test")


def _is_test_path(path: str) -> bool:
    return bool({"test", "tests"} & {part.casefold() for part in path.split("/")})


def _test_name_base(name: str) -> str:
    for suffix in _TEST_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def build_test_inventory(source_inventory: dict) -> dict:
    started = time.perf_counter()
    test_files = []
    test_classes = []
    fixture_classes = []
    source_types = []

    for file_record in source_inventory["files"]:
        path = file_record["path"]
        types = file_record.get("types", [])
        if _is_test_path(path):
            file_test_classes = []
            imports = [item["name"] for item in file_record.get("imports", [])]
            for type_info in types:
                methods = type_info.get("methods", [])
                test_methods = [
                    method
                    for method in methods
                    if set(method.get("annotations", [])) & _TEST_ANNOTATIONS
                ]
                lifecycle_methods = [
                    method
                    for method in methods
                    if set(method.get("annotations", [])) & _LIFECYCLE_ANNOTATIONS
                ]
                class_annotations = set(type_info.get("annotations", []))
                is_test_class = bool(test_methods or class_annotations & (_TEST_ANNOTATIONS | _INTEGRATION_ANNOTATIONS | _SLICE_ANNOTATIONS))
                if not is_test_class:
                    fixture_classes.append(
                        {
                            "name": type_info["name"],
                            "fully_qualified_name": type_info["fully_qualified_name"],
                            "path": path,
                            "evidence": type_info["evidence"],
                            "reason": "No recognized test annotation or test method was found.",
                        }
                    )
                    continue

                if class_annotations & _INTEGRATION_ANNOTATIONS or re.search(
                    r"integration|mysql|postgres|container", type_info["name"], re.IGNORECASE
                ):
                    classification = "integration"
                elif class_annotations & _SLICE_ANNOTATIONS:
                    classification = "slice"
                else:
                    classification = "unit_heuristic"

                mocking = sorted(
                    {
                        imported
                        for imported in imports
                        if any(marker.casefold() in imported.casefold() for marker in _MOCK_MARKERS)
                    }
                    | {
                        annotation
                        for method in methods
                        for annotation in method.get("annotations", [])
                        if annotation in {"Mock", "MockitoBean", "MockBean"}
                    }
                )
                test_class = {
                    "name": type_info["name"],
                    "fully_qualified_name": type_info["fully_qualified_name"],
                    "path": path,
                    "annotations": type_info.get("annotations", []),
                    "classification": classification,
                    "classification_basis": (
                        "Spring/JUnit annotations and class name; heuristic, not runtime inspection"
                    ),
                    "methods": [
                        {
                            "name": method["name"],
                            "identifier": f"{type_info['fully_qualified_name']}#{method['name']}",
                            "annotations": method.get("annotations", []),
                            "evidence": method["evidence"],
                        }
                        for method in test_methods
                    ],
                    "fixtures": [
                        {
                            "name": method["name"],
                            "annotations": method.get("annotations", []),
                            "evidence": method["evidence"],
                        }
                        for method in lifecycle_methods
                    ],
                    "helper_methods": [
                        method["name"]
                        for method in methods
                        if method not in test_methods and method not in lifecycle_methods
                    ],
                    "mocking_dependencies": mocking,
                    "test_configuration": sorted(
                        {
                            annotation
                            for annotation in class_annotations
                            if annotation in _INTEGRATION_ANNOTATIONS | _SLICE_ANNOTATIONS
                        }
                        | {
                            imported.rsplit(".", 1)[-1]
                            for imported in imports
                            if any(
                                marker in imported
                                for marker in (
                                    "SpringBootTest",
                                    "Testcontainers",
                                    "DynamicPropertySource",
                                    "AutoConfigureMockMvc",
                                )
                            )
                        }
                    ),
                    "evidence": type_info["evidence"],
                }
                file_test_classes.append(test_class)
                test_classes.append(test_class)

            test_files.append(
                {
                    "path": path,
                    "classes": file_test_classes,
                    "evidence": {"path": path, "line_start": None, "line_end": None},
                }
            )
        else:
            for type_info in types:
                source_types.append(
                    {
                        "name": type_info["name"],
                        "fully_qualified_name": type_info["fully_qualified_name"],
                        "path": path,
                        "evidence": type_info["evidence"],
                    }
                )

    relationships = []
    for source_type in source_types:
        source_base = source_type["name"]
        if source_base.endswith("Application"):
            source_aliases = {source_base, source_base.removesuffix("Application")}
        else:
            source_aliases = {source_base}
        matched = [
            test_class
            for test_class in test_classes
            if _test_name_base(test_class["name"]) in source_aliases
        ]
        if matched:
            for test_class in matched:
                relationships.append(
                    {
                        "source_type": source_type["fully_qualified_name"],
                        "source_evidence": source_type["evidence"],
                        "test_class": test_class["fully_qualified_name"],
                        "test_evidence": test_class["evidence"],
                        "status": "potential_name_match",
                        "basis": "Class-name convention only; semantic relationship is unverified.",
                    }
                )
        else:
            relationships.append(
                {
                    "source_type": source_type["fully_qualified_name"],
                    "source_evidence": source_type["evidence"],
                    "test_class": None,
                    "test_evidence": None,
                    "status": "no_name_match",
                    "basis": "No matching test class name was found; this does not prove absence of coverage.",
                }
            )

    test_files.sort(key=lambda item: item["path"])
    test_classes.sort(key=lambda item: item["fully_qualified_name"])
    fixture_classes.sort(key=lambda item: item["fully_qualified_name"])
    relationships.sort(key=lambda item: item["source_type"])
    return {
        "analysis_method": "Static annotation and class-name heuristics; tests were not executed.",
        "test_files": test_files,
        "test_classes": test_classes,
        "test_methods": [
            method
            for test_class in test_classes
            for method in test_class["methods"]
        ],
        "fixtures": fixture_classes,
        "source_test_relationships": relationships,
        "testing_criteria_traceability": [],
        "execution_status": "not_run",
        "metrics": {
            "test_files": len(test_files),
            "test_classes": len(test_classes),
            "test_methods": sum(len(test_class["methods"]) for test_class in test_classes),
            "fixture_classes": len(fixture_classes),
            "source_types_with_name_match": sum(
                relationship["status"] == "potential_name_match"
                for relationship in relationships
            ),
            "source_types_without_name_match": sum(
                relationship["status"] == "no_name_match"
                for relationship in relationships
            ),
            "inventory_seconds": round(time.perf_counter() - started, 6),
        },
    }
