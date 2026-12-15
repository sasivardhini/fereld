from setuptools import setup, find_packages

setup(
    name="fereld",
    version="1.6.1",
    description="Fereld - Self-hosted AI & serverless compute platform for any GPU or CPU node",
    author="OpenModal Contributors",
    packages=find_packages(),
    install_requires=[
        "cloudpickle>=3.0.0",
        "requests>=2.28.0",
        "websockets>=12.0",
        "pydantic>=2.0.0",
    ],
    entry_points={
        "console_scripts": [
            "fereld=openmodal.cli:main",
            "openmodal=openmodal.cli:main",
        ],
    },
    python_requires=">=3.9",
)

